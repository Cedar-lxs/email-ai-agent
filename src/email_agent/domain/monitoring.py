"""运行监控共用的告警状态、规则判定和通知记录。"""

from dataclasses import dataclass
from enum import Enum


class AlertStatus(str, Enum):
    """告警的跟进状态，人工确认后仍需检查异常是否恢复。"""

    OPEN = "open"  # 异常仍存在，尚未人工确认
    # 人工确认表示有人跟进。监控仍会把它计入活跃告警，直到异常恢复。
    ACKNOWLEDGED = "acknowledged"
    RESOLVED = "resolved"  # 异常已恢复，结束本轮跟进


class NotificationKind(str, Enum):
    """区分规则告警、邮件汇总和连通性测试。"""

    TRIGGERED = "triggered"  # 首次触发规则
    REMINDER = "reminder"  # 异常持续期间的跟进提醒
    RECOVERED = "recovered"  # 规则恢复正常
    MAIL_ACTIVITY = "mail_activity"  # 新增来信、草稿和转人工的汇总通知
    TEST = "test"  # 检查通知渠道是否可用


# 告警与通知分别记录状态，通知发送失败时仍需保留原告警。
class NotificationStatus(str, Enum):
    """通知从入队到外部提交的进度，决定后续能否补发。"""

    PENDING = "pending"  # 等待发送进程领取
    SENDING = "sending"  # 发送进程已领取，尚未提交
    # 已进入外部提交阶段，超时后不能推断为未送达。
    DISPATCHING = "dispatching"
    SENT = "sent"  # 通知渠道已确认接受
    FAILED = "failed"  # 本次通知未成功
    # 只保留审计，不能再被补发或计为发送成功。
    SUPPRESSED = "suppressed"


@dataclass(frozen=True)
class RuleEvaluation:
    """一条监控规则在本轮检查中的判定和证据。"""

    rule_key: str  # 标识同一条规则，用于连续跟踪异常
    active: bool  # 本次检查是否命中异常条件
    severity: str  # 告警级别，供分级展示和通知
    title: str  # 工作台和通知中的简短标题
    summary: str  # 异常情况及处理提示
    # 把本次观测值和当时的阈值一并保留，便于配置变更后复查告警原因。
    current_value: dict  # 本轮检查的实际指标
    threshold: dict  # 本次判定采用的阈值


@dataclass(frozen=True)
class PendingNotification:
    """发送进程领取的通知快照，提交和回写时都要核对租约。"""

    id: str  # 用于回写发送结果的通知 ID
    alert_id: str | None  # 关联的告警 ID，独立通知可为空
    kind: str  # 对应 NotificationKind 的事件类型
    payload: dict  # 本次发送使用的通知内容
    lease_owner: str = ""  # 领取通知的执行者标识
    lease_token: int = 0  # 随领取次数递增，用于拒绝过期回写
    created_at: str = ""  # 通知创建时间，区别于实际发送时间
