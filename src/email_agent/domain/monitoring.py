"""运行时监控组件共用的域值."""

from dataclasses import dataclass
from enum import Enum


class AlertStatus(str, Enum):
    OPEN = "open"
    # 人工确认表示有人跟进。监控仍会把它计入活跃告警，直到异常恢复。
    ACKNOWLEDGED = "acknowledged"
    RESOLVED = "resolved"


class NotificationKind(str, Enum):
    TRIGGERED = "triggered"
    REMINDER = "reminder"
    RECOVERED = "recovered"
    MAIL_ACTIVITY = "mail_activity"
    TEST = "test"


# 告警与通知分别记录状态，通知发送失败时仍需保留原告警。
class NotificationStatus(str, Enum):
    PENDING = "pending"
    SENDING = "sending"
    # 已进入外部提交阶段，超时后不能推断为未送达。
    DISPATCHING = "dispatching"
    SENT = "sent"
    FAILED = "failed"
    # 只保留审计，不能再被补发或计为发送成功。
    SUPPRESSED = "suppressed"


@dataclass(frozen=True)
class RuleEvaluation:
    rule_key: str
    active: bool
    severity: str
    title: str
    summary: str
    # 把本次观测值和当时的阈值一并保留，便于配置变更后复查告警原因。
    current_value: dict
    threshold: dict


@dataclass(frozen=True)
class PendingNotification:
    id: str
    alert_id: str | None
    kind: str
    payload: dict
    lease_owner: str = ""
    lease_token: int = 0
    created_at: str = ""
