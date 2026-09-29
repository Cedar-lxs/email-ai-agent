"""Domain values shared by runtime monitoring components."""
from dataclasses import dataclass
from enum import Enum


class AlertStatus(str, Enum):
    OPEN = "open"
    ACKNOWLEDGED = "acknowledged"
    RESOLVED = "resolved"


class NotificationKind(str, Enum):
    TRIGGERED = "triggered"
    REMINDER = "reminder"
    RECOVERED = "recovered"
    TEST = "test"


class NotificationStatus(str, Enum):
    PENDING = "pending"
    SENDING = "sending"
    SENT = "sent"
    FAILED = "failed"


@dataclass(frozen=True)
class RuleEvaluation:
    rule_key: str
    active: bool
    severity: str
    title: str
    summary: str
    current_value: dict
    threshold: dict


@dataclass(frozen=True)
class PendingNotification:
    id: str
    alert_id: str | None
    kind: str
    payload: dict

