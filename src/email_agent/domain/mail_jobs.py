"""收件任务与投递记录分别跟踪进度，避免把邮件处理完成误判为发送成功。"""

from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum


class JobStatus(str, Enum):
    """一封来信从入队到处理结束的状态，包含人工介入和异常分支。"""

    PENDING = "pending"  # 原件已入队，等待领取
    PROCESSING = "processing"  # 处理者持有租约，正在分析来信
    RETRY_WAIT = "retry_wait"  # 暂时失败，等待下次重试时间
    SEND_PREPARED = "send_prepared"  # 投递记录已创建，尚未进入发送阶段
    SENDING = "sending"  # 已进入 SMTP 投递阶段
    DRAFT_READY = "draft_ready"  # 已生成草稿，等待审核
    ESCALATED = "escalated"  # 交由人工继续处理
    SENT = "sent"  # 投递已确认，任务结束
    AWAITING_CONFIRMATION = "awaiting_confirmation"  # 无法确定投递结果，须先核实再决定是否重发
    DEAD_LETTER = "dead_letter"  # 停止自动重试，等待人工处置
    SKIPPED_STALE = "skipped_stale"  # 超出允许处理的来信时间范围
    SKIPPED_PROMOTION = "skipped_promotion"  # 已排除的平台通知或推广邮件，保留邮箱原有已读状态
    DUPLICATE = "duplicate"  # 已存在相同邮件的处理记录


class DeliveryCancelledError(ValueError):
    """准备中的投递已撤销。旧执行者必须停止，不得提交给 SMTP。"""


class JobLeaseLostError(ValueError):
    """本轮领取已失效。迟到的处理结果不能覆盖当前任务。"""


@dataclass(frozen=True)
class JobLease:
    """每次领取的身份随异步任务传递，写入方在自己的数据库事务内核验。"""

    job_id: str  # 被领取的收件任务 ID
    owner: str  # 本次领取的持有者标识
    # 在指定数据库连接上核验任务和持有者的回调
    _validate: Callable[[object, str, str], None] = field(repr=False, compare=False)

    def assert_processing(self, conn) -> None:
        """在调用方的写事务中核对租约，任务易主时拒绝写入。"""
        self._validate(conn, self.job_id, self.owner)


# 在异步调用链中传递当前领取凭据，未领取任务时为空。
current_job_lease: ContextVar[JobLease | None] = ContextVar("current_job_lease", default=None)


class DeliveryStatus(str, Enum):
    """一次外发尝试的状态，决定能否安全重试。"""

    PREPARED = "prepared"  # 待发送的收件地址和正文已保存
    SENDING = "sending"  # 已开始发送，发生中断时需核实结果
    # 只表示 SMTP 服务器已接受邮件，无法据此判断收件人是否已收到或阅读。
    ACCEPTED = "accepted"
    # 投递可能已发生。只有明确尚未发送的失败才归为 FAILED_SAFE。
    UNCERTAIN = "uncertain"
    FAILED_SAFE = "failed_safe"  # 能确定没有发出，可以重新安排投递
    CANCELLED = "cancelled"  # 本次投递作废，旧执行者不得继续发送


@dataclass(frozen=True)
class MailboxCursor:
    """标记一个邮箱文件夹的扫描进度，重连后据此继续收件。"""

    account: str  # 收件邮箱账号
    folder: str  # 该游标所属的 IMAP 文件夹
    # 同一账号和文件夹的 UIDVALIDITY 变化后，旧 UID 游标不再适用。
    uid_validity: str
    last_scanned_uid: int  # 已扫描到的最大 UID，补偿重试另行记录


# 自动处理到此结束。待审核草稿和死信仍可由人工操作进入下一状态。
TERMINAL_JOB_STATUSES = {
    JobStatus.DRAFT_READY,
    JobStatus.ESCALATED,
    JobStatus.SENT,
    JobStatus.DEAD_LETTER,
    JobStatus.SKIPPED_STALE,
    JobStatus.SKIPPED_PROMOTION,
    JobStatus.DUPLICATE,
}

# 按当前任务状态列出允许的下一步，限制失败重试和人工干预。
JOB_TRANSITIONS = {
    JobStatus.PENDING: {JobStatus.PROCESSING},
    JobStatus.RETRY_WAIT: {JobStatus.PROCESSING, JobStatus.ESCALATED},
    JobStatus.PROCESSING: {
        JobStatus.RETRY_WAIT,
        JobStatus.SEND_PREPARED,
        JobStatus.DRAFT_READY,
        JobStatus.ESCALATED,
        JobStatus.DEAD_LETTER,
        JobStatus.SKIPPED_STALE,
        JobStatus.SKIPPED_PROMOTION,
        JobStatus.DUPLICATE,
    },
    JobStatus.SEND_PREPARED: {
        JobStatus.SENDING,
        JobStatus.RETRY_WAIT,
        JobStatus.DRAFT_READY,
        JobStatus.DEAD_LETTER,
        JobStatus.AWAITING_CONFIRMATION,
    },
    # 人工重新起草被驳回时回到原工单，普通草稿仍沿用原有拒绝流程。
    JobStatus.DRAFT_READY: {JobStatus.SEND_PREPARED, JobStatus.ESCALATED},
    # 过滤箱恢复只能进入人工队列。人工发起的重新起草只能生成待审核草稿。
    JobStatus.SKIPPED_PROMOTION: {JobStatus.ESCALATED},
    JobStatus.ESCALATED: {JobStatus.DRAFT_READY},
    # SMTP 已开始投递后，结果不明的邮件必须先确认，不能直接放回重试队列。
    JobStatus.SENDING: {JobStatus.SENT, JobStatus.AWAITING_CONFIRMATION},
    JobStatus.AWAITING_CONFIRMATION: {
        JobStatus.SEND_PREPARED,
        JobStatus.SENT,
        JobStatus.ESCALATED,
    },
    JobStatus.DEAD_LETTER: {JobStatus.PENDING, JobStatus.ESCALATED, JobStatus.DUPLICATE},
}

# 投递结果不明时只允许确认或撤销，防止原记录再次发送。
DELIVERY_TRANSITIONS = {
    DeliveryStatus.PREPARED: {
        DeliveryStatus.SENDING,
        DeliveryStatus.FAILED_SAFE,
        DeliveryStatus.UNCERTAIN,
        DeliveryStatus.CANCELLED,
    },
    DeliveryStatus.SENDING: {
        DeliveryStatus.ACCEPTED,
        DeliveryStatus.UNCERTAIN,
    },
    DeliveryStatus.UNCERTAIN: {
        DeliveryStatus.ACCEPTED,
        DeliveryStatus.CANCELLED,
    },
}


def require_transition(current, target, allowed) -> None:
    """校验任务或投递能否从当前状态转到目标状态，非法转换抛出 ValueError。"""
    # 业务层使用枚举，数据库保存字符串。先统一表示，再检查状态转换是否合法。
    current_value = current.value if isinstance(current, Enum) else str(current)
    target_value = target.value if isinstance(target, Enum) else str(target)
    allowed_values = {
        item.value if isinstance(item, Enum) else str(item)
        for item in allowed.get(current_value, allowed.get(current, set()))
    }
    if target_value not in allowed_values:
        raise ValueError(f"非法状态转换: {current_value} -> {target_value}")
