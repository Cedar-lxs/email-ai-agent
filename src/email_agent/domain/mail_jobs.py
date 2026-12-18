"""收件任务与投递记录分别跟踪进度，避免把邮件处理完成误判为发送成功。"""

from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum


class JobStatus(str, Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    RETRY_WAIT = "retry_wait"
    SEND_PREPARED = "send_prepared"
    SENDING = "sending"
    DRAFT_READY = "draft_ready"
    ESCALATED = "escalated"
    SENT = "sent"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    DEAD_LETTER = "dead_letter"
    SKIPPED_STALE = "skipped_stale"
    DUPLICATE = "duplicate"


class DeliveryCancelledError(ValueError):
    """准备中的投递已撤销。旧执行者必须停止，不得提交给 SMTP。"""


class JobLeaseLostError(ValueError):
    """本轮领取已失效。迟到的处理结果不能覆盖当前任务。"""


@dataclass(frozen=True)
class JobLease:
    """每次领取的身份随异步任务传递，写入方在自己的数据库事务内核验。"""

    job_id: str
    owner: str
    _validate: Callable[[object, str, str], None] = field(repr=False, compare=False)

    def assert_processing(self, conn) -> None:
        self._validate(conn, self.job_id, self.owner)


current_job_lease: ContextVar[JobLease | None] = ContextVar("current_job_lease", default=None)


class DeliveryStatus(str, Enum):
    PREPARED = "prepared"
    SENDING = "sending"
    # 只表示 SMTP 服务器已接受邮件，无法据此判断收件人是否已收到或阅读。
    ACCEPTED = "accepted"
    # 投递可能已发生。只有明确尚未发送的失败才归为 FAILED_SAFE。
    UNCERTAIN = "uncertain"
    FAILED_SAFE = "failed_safe"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class MailboxCursor:
    account: str
    folder: str
    # 同一账号和文件夹的 UIDVALIDITY 变化后，旧 UID 游标不再适用。
    uid_validity: str
    last_scanned_uid: int


# 自动处理到此结束。待审核草稿和死信仍可由人工操作进入下一状态。
TERMINAL_JOB_STATUSES = {
    JobStatus.DRAFT_READY,
    JobStatus.ESCALATED,
    JobStatus.SENT,
    JobStatus.DEAD_LETTER,
    JobStatus.SKIPPED_STALE,
    JobStatus.DUPLICATE,
}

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
        JobStatus.DUPLICATE,
    },
    JobStatus.SEND_PREPARED: {
        JobStatus.SENDING,
        JobStatus.RETRY_WAIT,
        JobStatus.DRAFT_READY,
        JobStatus.DEAD_LETTER,
        JobStatus.AWAITING_CONFIRMATION,
    },
    JobStatus.DRAFT_READY: {JobStatus.SEND_PREPARED},
    # SMTP 已开始投递后，结果不明的邮件必须先确认，不能直接放回重试队列。
    JobStatus.SENDING: {JobStatus.SENT, JobStatus.AWAITING_CONFIRMATION},
    JobStatus.AWAITING_CONFIRMATION: {
        JobStatus.SEND_PREPARED,
        JobStatus.SENT,
        JobStatus.ESCALATED,
    },
    JobStatus.DEAD_LETTER: {JobStatus.PENDING, JobStatus.ESCALATED, JobStatus.DUPLICATE},
}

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
    # 业务层使用枚举，数据库保存字符串。先统一表示，再检查状态转换是否合法。
    current_value = current.value if isinstance(current, Enum) else str(current)
    target_value = target.value if isinstance(target, Enum) else str(target)
    allowed_values = {
        item.value if isinstance(item, Enum) else str(item)
        for item in allowed.get(current_value, allowed.get(current, set()))
    }
    if target_value not in allowed_values:
        raise ValueError(f"非法状态转换: {current_value} -> {target_value}")
