"""健康事件、告警与通知租约的 SQLite 持久化存储."""

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta

from email_agent.domain.monitoring import (
    AlertStatus,
    NotificationKind,
    NotificationStatus,
    PendingNotification,
    RuleEvaluation,
)
from email_agent.infrastructure.mail_scope import register_mail_scope
from email_agent.infrastructure.ticket_store import TicketStore


class MonitoringStore:
    """保存运行健康记录、告警状态和待发通知，支持多个进程轮流领取通知。"""

    # 允许写入健康事件的诊断指标，duration_ms 的单位为毫秒。
    SAFE_METADATA_KEYS = {"attempts", "duration_ms", "item_count", "error_class"}
    # 命中任一敏感键即拒绝整条元数据，避免正文或密钥进入监控表。
    SENSITIVE_METADATA_KEYS = {
        "attachment",
        "body",
        "content",
        "email",
        "prompt",
        "secret",
        "token",
        "webhook",
    }
    # 告警列表可用的筛选值，区别于通知自身的发送状态。
    ALERT_STATUSES = {status.value for status in AlertStatus}

    def __init__(self, db, clock=None):
        """初始化监控记录及通知队列，沿用业务库已有的订阅进度。"""
        # 提供邮件库路径，以便在同一事务中读取邮件并登记通知。
        self.db = db
        # 用于计算告警冷却期、通知租约和数据保留期限的时钟。
        self.clock = clock or datetime.now
        # 兼容未显式传递领取凭证的旧调用，每个线程分别暂存凭证。
        self._legacy_claims = threading.local()
        self._init_schema()

    @staticmethod
    def timestamp(value: datetime) -> str:
        """将监控时间统一保存到微秒，便于按时间范围筛选事件。"""
        return value.strftime("%Y-%m-%d %H:%M:%S.%f")

    def _now_value(self) -> datetime:
        """读取本轮检查的基准时间，供计算到期和恢复时限。"""
        return self.clock()

    def _now(self) -> str:
        """返回可直接写入监控表的本地时间字符串。"""
        return self.timestamp(self._now_value())

    @contextmanager
    def _connect(self):
        """为一次监控操作提供独立事务，成功提交，异常回滚并关闭连接。"""
        conn = sqlite3.connect(self.db.db_path, timeout=15)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self):
        """创建监控表及索引，并兼容旧版的邮件通知计数方式。"""
        with self._connect() as conn:
            # healthy_checks 记录连续健康次数，last_notified_at 是计算提醒冷却期的起点。
            # attempt_count 兼作当前通知的领取令牌，与 lease_owner 一起校验回执归属。
            # job_floor 和 alert_floor 保存启用订阅时的记录边界，避免补发历史动态。
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS health_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    component TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    provider TEXT NOT NULL DEFAULT '',
                    error_code TEXT NOT NULL DEFAULT '',
                    http_status INTEGER,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    occurred_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_health_component_time
                    ON health_events(component, operation, occurred_at);
                CREATE INDEX IF NOT EXISTS ix_health_outcome_time
                    ON health_events(outcome, occurred_at);

                CREATE TABLE IF NOT EXISTS monitor_heartbeats (
                    task_key TEXT PRIMARY KEY,
                    first_started_at TEXT,
                    started_at TEXT,
                    succeeded_at TEXT,
                    failed_at TEXT,
                    last_status TEXT NOT NULL,
                    last_error_code TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS monitor_alerts (
                    id TEXT PRIMARY KEY,
                    rule_key TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    status TEXT NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    current_value_json TEXT NOT NULL DEFAULT '{}',
                    threshold_json TEXT NOT NULL DEFAULT '{}',
                    healthy_checks INTEGER NOT NULL DEFAULT 0,
                    first_triggered_at TEXT NOT NULL,
                    last_triggered_at TEXT NOT NULL,
                    acknowledged_at TEXT,
                    acknowledged_by TEXT NOT NULL DEFAULT '',
                    acknowledgment_reason TEXT NOT NULL DEFAULT '',
                    resolved_at TEXT,
                    last_notified_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_monitor_alerts_status_time
                    ON monitor_alerts(status, updated_at);
                CREATE UNIQUE INDEX IF NOT EXISTS uq_monitor_active_rule
                    ON monitor_alerts(rule_key)
                    WHERE status IN ('open', 'acknowledged');

                CREATE TABLE IF NOT EXISTS alert_notifications (
                    id TEXT PRIMARY KEY,
                    alert_id TEXT,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT,
                    lease_owner TEXT,
                    lease_expires_at TEXT,
                    response_code INTEGER,
                    error_code TEXT NOT NULL DEFAULT '',
                    error_summary TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    sent_at TEXT,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(alert_id) REFERENCES monitor_alerts(id)
                );
                CREATE INDEX IF NOT EXISTS ix_alert_notifications_due
                    ON alert_notifications(status, next_attempt_at, created_at);
                CREATE INDEX IF NOT EXISTS ix_alert_notifications_alert
                    ON alert_notifications(alert_id, created_at);

                CREATE TABLE IF NOT EXISTS mail_notification_subscription (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    enabled INTEGER NOT NULL,
                    job_floor INTEGER NOT NULL,
                    alert_floor INTEGER NOT NULL,
                    ticket_reminders_ready INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS mail_message_receipts (
                    message_id TEXT PRIMARY KEY,
                    draft_counted INTEGER NOT NULL,
                    escalation_counted INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ticket_reminder_receipts (
                    message_id TEXT PRIMARY KEY,
                    cycle_start TEXT NOT NULL
                );
            """)
            conn.execute("BEGIN IMMEDIATE")
            subscription_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(mail_notification_subscription)")
            }
            if "ticket_reminders_ready" not in subscription_columns:
                # 旧版订阅用两项都已计数标记历史原件。升级仅做一次保守迁移，
                # 防止历史原件重收后因新任务的行号较大而产生超时催办。
                conn.execute("""ALTER TABLE mail_notification_subscription
                              ADD COLUMN ticket_reminders_ready INTEGER NOT NULL DEFAULT 1""")
                conn.execute("""
                    INSERT OR IGNORE INTO ticket_reminder_receipts(message_id,cycle_start)
                    SELECT message_id, '*' FROM mail_message_receipts
                    WHERE draft_counted=1 AND escalation_counted=1
                """)
            heartbeat_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(monitor_heartbeats)")
            }
            if "first_started_at" not in heartbeat_columns:
                conn.execute("ALTER TABLE monitor_heartbeats ADD COLUMN first_started_at TEXT")
                conn.execute("""
                    UPDATE monitor_heartbeats
                    SET first_started_at=COALESCE(started_at, updated_at)
                    WHERE first_started_at IS NULL
                """)

    @classmethod
    def _clean_metadata(cls, metadata: dict | None) -> dict:
        """筛选可落库的标量字段，单个文本限 200 字符，编码后总量限 2048 字节。"""
        metadata = metadata or {}
        # 敏感字段直接拒绝，其他未列入白名单的字段仅忽略，避免任意业务数据进入监控表。
        lowered = {str(key).lower() for key in metadata}
        if lowered & cls.SENSITIVE_METADATA_KEYS:
            raise ValueError("健康事件元数据包含敏感字段")
        clean = {}
        for key, value in metadata.items():
            key = str(key)
            if key not in cls.SAFE_METADATA_KEYS:
                continue
            if isinstance(value, (str, int, float, bool)) or value is None:
                clean[key] = value[:200] if isinstance(value, str) else value
        encoded = json.dumps(clean, ensure_ascii=False)
        if len(encoded.encode("utf-8")) > 2048:
            raise ValueError("健康事件元数据过长")
        return clean

    def record_event(
        self,
        component: str,
        operation: str,
        outcome: str,
        provider: str = "",
        error_code: str = "",
        http_status: int | None = None,
        metadata: dict | None = None,
    ) -> int:
        """记录一次组件调用的成功或失败及诊断信息，返回事件编号。"""
        if outcome not in {"success", "failure"}:
            raise ValueError("健康事件结果无效")
        clean = self._clean_metadata(metadata)
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO health_events
                    (component, operation, outcome, provider, error_code,
                     http_status, metadata_json, occurred_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    str(component)[:64],
                    str(operation)[:64],
                    outcome,
                    str(provider or "")[:64],
                    str(error_code or "")[:100],
                    int(http_status) if http_status is not None else None,
                    json.dumps(clean, ensure_ascii=False),
                    self._now(),
                ),
            )
            return int(cursor.lastrowid)

    def recent_events(
        self,
        component: str | None = None,
        operation: str | None = None,
        since: datetime | None = None,
        provider: str | None = None,
    ):
        """按组件、操作和服务商过滤健康事件，起始时间包含在查询范围内。"""
        sql = "SELECT * FROM health_events WHERE 1=1"
        params = []
        for clause, value in (
            ("component=?", component),
            ("operation=?", operation),
            ("provider=?", provider),
        ):
            if value is not None:
                sql += f" AND {clause}"
                params.append(value)
        if since is not None:
            sql += " AND occurred_at>=?"
            params.append(self.timestamp(since))
        sql += " ORDER BY occurred_at, id"
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    def start_heartbeat(self, task_key: str):
        """标记任务开始运行，保留首次启动时间以便判断是否从未成功。"""
        now = self._now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO monitor_heartbeats
                    (task_key, first_started_at, started_at, last_status, updated_at)
                VALUES (?, ?, ?, 'running', ?)
                ON CONFLICT(task_key) DO UPDATE SET
                    started_at=excluded.started_at,
                    last_status='running',
                    updated_at=excluded.updated_at
            """,
                (task_key, now, now, now),
            )

    def finish_heartbeat(self, task_key: str, success: bool, error_code: str = ""):
        """写入本轮执行结果和错误码，成功后清空上次错误码。"""
        now = self._now()
        status = "success" if success else "failure"
        # 成功和失败分别保留最近一次时间，便于区分最近运行结果和持续失败时长。
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO monitor_heartbeats
                    (task_key, first_started_at, started_at, succeeded_at, failed_at,
                     last_status, last_error_code, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_key) DO UPDATE SET
                    succeeded_at=CASE WHEN excluded.last_status='success'
                        THEN excluded.updated_at ELSE monitor_heartbeats.succeeded_at END,
                    failed_at=CASE WHEN excluded.last_status='failure'
                        THEN excluded.updated_at ELSE monitor_heartbeats.failed_at END,
                    last_status=excluded.last_status,
                    last_error_code=excluded.last_error_code,
                    updated_at=excluded.updated_at
            """,
                (
                    task_key,
                    now,
                    now,
                    now if success else None,
                    None if success else now,
                    status,
                    "" if success else str(error_code)[:100],
                    now,
                ),
            )

    def get_heartbeat(self, task_key: str):
        """查询指定任务的最近运行状态和时间，尚无记录时返回 None。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM monitor_heartbeats WHERE task_key=?", (task_key,)
            ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _payload(evaluation: RuleEvaluation) -> dict:
        """提取告警标题、严重程度、当前指标及阈值，作为通知内容。"""
        return {
            "rule_key": evaluation.rule_key,
            "severity": evaluation.severity,
            "title": evaluation.title,
            "summary": evaluation.summary,
            "current_value": evaluation.current_value,
            "threshold": evaluation.threshold,
        }

    def _queue_notification(
        self, conn, alert_id: str | None, kind: str, payload: dict, now: str
    ) -> str:
        """在调用方事务中将通知登记为待发送，并返回通知编号。"""
        # 将触发时的指标和阈值随通知保存，稍后补发时仍可还原当时的告警内容。
        notification_id = str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO alert_notifications
                (id, alert_id, kind, status, payload_json, next_attempt_at,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
            (
                notification_id,
                alert_id,
                kind,
                NotificationStatus.PENDING.value,
                json.dumps(payload, ensure_ascii=False),
                now,
                now,
                now,
            ),
        )
        return notification_id

    def apply_evaluation(
        self, evaluation: RuleEvaluation, recovery_checks: int, reminder_cooldown_minutes: int
    ) -> list[str]:
        """按规则结果、连续恢复次数和提醒冷却期更新告警，返回新建通知编号。"""
        now_value = self._now_value()
        now = self.timestamp(now_value)
        created = []
        # 查询活动告警、更新状态和通知入队共用写事务，避免并发检查重复触发通知。
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM monitor_alerts
                WHERE rule_key=? AND status IN ('open','acknowledged')
            """,
                (evaluation.rule_key,),
            ).fetchone()
            current_json = json.dumps(evaluation.current_value, ensure_ascii=False)
            threshold_json = json.dumps(evaluation.threshold, ensure_ascii=False)
            if evaluation.active and row is None:
                alert_id = str(uuid.uuid4())
                conn.execute(
                    """
                    INSERT INTO monitor_alerts
                        (id, rule_key, severity, status, title, summary,
                         current_value_json, threshold_json, healthy_checks,
                         first_triggered_at, last_triggered_at, last_notified_at,
                         created_at, updated_at)
                    VALUES (?, ?, ?, 'open', ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
                """,
                    (
                        alert_id,
                        evaluation.rule_key,
                        evaluation.severity,
                        evaluation.title,
                        evaluation.summary,
                        current_json,
                        threshold_json,
                        now,
                        now,
                        now,
                        now,
                        now,
                    ),
                )
                created.append(
                    self._queue_notification(
                        conn,
                        alert_id,
                        NotificationKind.TRIGGERED.value,
                        self._payload(evaluation),
                        now,
                    )
                )
            elif evaluation.active:
                conn.execute(
                    """
                    UPDATE monitor_alerts SET severity=?, title=?, summary=?,
                        current_value_json=?, threshold_json=?, healthy_checks=0,
                        last_triggered_at=?, updated_at=? WHERE id=?
                """,
                    (
                        evaluation.severity,
                        evaluation.title,
                        evaluation.summary,
                        current_json,
                        threshold_json,
                        now,
                        now,
                        row["id"],
                    ),
                )
                last_notified = (
                    datetime.strptime(row["last_notified_at"], "%Y-%m-%d %H:%M:%S.%f")
                    if row["last_notified_at"]
                    else None
                )
                due = not last_notified or now_value - last_notified >= timedelta(
                    minutes=max(1, int(reminder_cooldown_minutes))
                )
                # 人工确认只停止提醒，后续检查仍需跟踪这次故障是否恢复。
                if row["status"] == AlertStatus.OPEN.value and due:
                    created.append(
                        self._queue_notification(
                            conn,
                            row["id"],
                            NotificationKind.REMINDER.value,
                            self._payload(evaluation),
                            now,
                        )
                    )
                    conn.execute(
                        "UPDATE monitor_alerts SET last_notified_at=? WHERE id=?",
                        (now, row["id"]),
                    )
            elif row is not None:
                # 连续正常次数达到配置阈值才发恢复通知，避免短暂波动引起反复告警。
                checks = int(row["healthy_checks"] or 0) + 1
                if checks >= max(1, int(recovery_checks)):
                    conn.execute(
                        """
                        UPDATE monitor_alerts SET status='resolved', summary=?,
                            current_value_json=?, threshold_json=?, healthy_checks=?,
                            resolved_at=?, last_notified_at=?, updated_at=? WHERE id=?
                    """,
                        (
                            evaluation.summary,
                            current_json,
                            threshold_json,
                            checks,
                            now,
                            now,
                            now,
                            row["id"],
                        ),
                    )
                    payload = self._payload(evaluation)
                    payload["recovered"] = True
                    created.append(
                        self._queue_notification(
                            conn,
                            row["id"],
                            NotificationKind.RECOVERED.value,
                            payload,
                            now,
                        )
                    )
                else:
                    conn.execute(
                        """
                        UPDATE monitor_alerts SET healthy_checks=?, summary=?,
                            current_value_json=?, threshold_json=?, updated_at=? WHERE id=?
                    """,
                        (
                            checks,
                            evaluation.summary,
                            current_json,
                            threshold_json,
                            now,
                            row["id"],
                        ),
                    )
            if created:
                # 新提醒或新一轮故障取代之前未提交的通知，停用通道时同样保留审计。
                self._suppress_obsolete(conn, now)
        return created

    def acknowledge_alert(self, alert_id: str, actor: str, reason: str):
        """登记未恢复告警的确认人和原因，并停发已失效的提醒。"""
        actor = str(actor or "").strip()
        reason = str(reason or "").strip()
        if not actor:
            raise ValueError("操作人不能为空")
        if not 3 <= len(reason) <= 500:
            raise ValueError("确认原因长度必须为 3-500 个字符")
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM monitor_alerts WHERE id=?", (alert_id,)).fetchone()
            if not row:
                raise KeyError(alert_id)
            if row["status"] == AlertStatus.RESOLVED.value:
                raise ValueError("已恢复告警不能确认")
            conn.execute(
                """
                UPDATE monitor_alerts SET status='acknowledged', acknowledged_at=?,
                    acknowledged_by=?, acknowledgment_reason=?, updated_at=? WHERE id=?
            """,
                (now, actor, reason, now, alert_id),
            )
            self._suppress_obsolete(conn, now)
            updated = conn.execute(
                "SELECT * FROM monitor_alerts WHERE id=?", (alert_id,)
            ).fetchone()
            return self._alert_dict(updated)

    @staticmethod
    def _alert_dict(row) -> dict:
        """还原告警的指标和阈值对象，无法解码时使用空字典。"""
        item = dict(row)
        for key in ("current_value_json", "threshold_json"):
            target = key.removesuffix("_json")
            try:
                item[target] = json.loads(item.pop(key) or "{}")
            except (json.JSONDecodeError, TypeError):
                item[target] = {}
        return item

    def list_alerts(self, statuses, page: int = 1, page_size: int = 20):
        """按指定状态查询告警，最近更新的排在前面，每页最多 100 条。"""
        values = tuple(str(status) for status in statuses)
        if not values or not set(values) <= self.ALERT_STATUSES:
            raise ValueError("告警状态无效")
        page = max(1, int(page))
        page_size = min(100, max(1, int(page_size)))
        placeholders = ",".join("?" for _ in values)
        with self._connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM monitor_alerts WHERE status IN ({placeholders})",
                values,
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT * FROM monitor_alerts WHERE status IN ({placeholders})
                ORDER BY updated_at DESC, id LIMIT ? OFFSET ?
            """,
                (*values, page_size, (page - 1) * page_size),
            ).fetchall()
        return {
            "alerts": [self._alert_dict(row) for row in rows],
            "total": int(total),
            "page": page,
            "page_size": page_size,
        }

    def alert_counts(self) -> dict:
        """汇总各状态的告警数量，严重程度仅统计未恢复的告警。"""
        counts = {
            "open": 0,
            "acknowledged": 0,
            "resolved": 0,
            "active": 0,
            "critical": 0,
            "warning": 0,
        }
        with self._connect() as conn:
            rows = conn.execute("""
                SELECT status, severity, COUNT(*) AS total
                FROM monitor_alerts
                GROUP BY status, severity
            """).fetchall()
        for row in rows:
            status = str(row["status"])
            severity = str(row["severity"])
            total = int(row["total"])
            if status in counts:
                counts[status] += total
            if status in {AlertStatus.OPEN.value, AlertStatus.ACKNOWLEDGED.value}:
                counts["active"] += total
                if severity in {"critical", "warning"}:
                    counts[severity] += total
        return counts

    def get_alert_detail(self, alert_id: str):
        """返回告警详情及通知发送记录，不包括通知正文。"""
        with self._connect() as conn:
            alert = conn.execute("SELECT * FROM monitor_alerts WHERE id=?", (alert_id,)).fetchone()
            if not alert:
                return None
            rows = conn.execute(
                """
                SELECT id, alert_id, kind, status, attempt_count, response_code,
                       error_code, error_summary, created_at, sent_at, updated_at
                FROM alert_notifications WHERE alert_id=? ORDER BY created_at, id
            """,
                (alert_id,),
            ).fetchall()
        return {
            "alert": self._alert_dict(alert),
            "notifications": [dict(row) for row in rows],
        }

    def queue_test_notification(self, payload: dict) -> str:
        """创建一条与告警无关的测试通知，返回编号供单独领取。"""
        now = self._now()
        with self._connect() as conn:
            return self._queue_notification(conn, None, NotificationKind.TEST.value, payload, now)

    @staticmethod
    def _has_mail_sources(conn) -> bool:
        """检查任务、邮件和投递三张表是否齐备，以判断能否订阅邮件动态。"""
        # 监控工具也可独立运行，不应在缺少收件库时默认从第一封开始推送。
        count = conn.execute("""
            SELECT COUNT(*) FROM sqlite_master WHERE type='table'
              AND name IN ('mail_jobs','processed_emails','outbound_deliveries')
        """).fetchone()[0]
        return count == 3

    def mail_notifications_enabled(self) -> bool:
        """读取邮件动态订阅开关，尚未登记订阅时返回 False。"""
        with self._connect() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM mail_notification_subscription WHERE enabled=1"
                ).fetchone()
                is not None
            )

    def enable_mail_notifications(self) -> bool:
        """测试成功后显式订阅。与收件、告警共用写锁，以提交顺序划定起点。"""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._has_mail_sources(conn):
                return False
            if conn.execute(
                "SELECT 1 FROM mail_notification_subscription WHERE enabled=1"
            ).fetchone():
                return True
            conn.execute("""
                INSERT OR REPLACE INTO mail_notification_subscription
                    (id, enabled, job_floor, alert_floor)
                VALUES (1, 1, (SELECT COALESCE(MAX(rowid),0) FROM mail_jobs),
                              (SELECT COALESCE(MAX(rowid),0) FROM monitor_alerts))
            """)
            # 早期版本只有工单、没有收件任务。重新拉取这些原件时也不能当成新邮件。
            conn.execute("""
                INSERT INTO mail_message_receipts(message_id,draft_counted,escalation_counted)
                SELECT p.message_id,1,1 FROM processed_emails p
                WHERE NOT EXISTS (SELECT 1 FROM mail_jobs j WHERE j.message_id=p.message_id)
            """)
            conn.execute("""
                INSERT OR IGNORE INTO ticket_reminder_receipts(message_id,cycle_start)
                SELECT message_id, '*' FROM mail_message_receipts
            """)
            # 仅撤销尚未提交的领取。已向外发送的请求仍由原租约记录最终结果。
            self._suppress_obsolete(conn, self._now())
            return True

    def disable_mail_notifications(self) -> None:
        """关闭后不补发。重新开启会建立新起点，因此无需继续保存旧邮件的计数标记。"""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE mail_notification_subscription SET enabled=0")
            conn.execute("DELETE FROM mail_message_receipts")
            conn.execute("DELETE FROM ticket_reminder_receipts")
            conn.execute(
                """
                UPDATE alert_notifications SET status='suppressed', next_attempt_at=NULL,
                    lease_owner=NULL, lease_expires_at=NULL, updated_at=?,
                    error_code='subscription_disabled', error_summary='邮件提醒已停用，停止补发'
                WHERE kind='mail_activity' AND (status IN ('pending','sending')
                    OR (status='failed' AND next_attempt_at IS NOT NULL))
                """,
                (self._now(),),
            )
            # 正在提交的请求不能撤回。保留租约以记录真实结果，即使期间重新启用也不重试。
            conn.execute("""
                UPDATE alert_notifications SET error_code='subscription_disabled'
                WHERE kind='mail_activity' AND status='dispatching'
            """)

    def collect_mail_notifications(self) -> str | None:
        """每次轮询最多入队一条。工单解析后识别自发件，后续转为草稿或人工时分别计数。"""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            subscription = conn.execute(
                "SELECT job_floor FROM mail_notification_subscription WHERE enabled=1"
            ).fetchone()
            if not subscription or not self._has_mail_sources(conn):
                return None

            register_mail_scope(conn)
            # 同一 Message-ID 只认最早的收件任务，防止 UID 重置或重收历史原件。
            # 已有投递记录时沿用审核入口的判断，不能把旧草稿当作仍需审核的邮件。
            rows = conn.execute(
                """
                SELECT j.message_id, r.message_id IS NULL AS is_new,
                    j.status='draft_ready' AND p.status='draft_ready'
                        AND NOT COALESCE(r.draft_counted,0) AS draft,
                    j.status='escalated' AND p.status='escalated'
                        AND NOT COALESCE(r.escalation_counted,0) AS escalated,
                    EXISTS (SELECT 1 FROM outbound_deliveries d
                            WHERE d.business_message_id=j.message_id
                              AND d.status IN ('prepared','sending','uncertain','accepted')
                    ) AS has_delivery
                FROM mail_jobs j
                JOIN processed_emails p ON p.message_id=j.message_id
                LEFT JOIN mail_message_receipts r ON r.message_id=j.message_id
                WHERE j.rowid>? AND j.folder='INBOX' AND j.imap_uid>0 AND j.message_id<>''
                  AND j.status NOT IN ('duplicate','skipped_stale','skipped_promotion')
                  AND p.status NOT IN ('skipped_self','duplicate','skipped_stale','skipped_promotion')
                  AND lower(trim(p.sender))<>lower(trim(j.account))
                  AND NOT EXISTS (SELECT 1 FROM mail_jobs earlier
                                  WHERE earlier.message_id=j.message_id AND earlier.rowid<j.rowid)
                  AND (r.message_id IS NULL
                       OR (j.status='draft_ready' AND r.draft_counted=0)
                       OR (j.status='escalated' AND r.escalation_counted=0))
                  AND NOT mail_excluded(p.sender, p.subject, p.original_body, p.message_id)
                """,
                (subscription["job_floor"],),
            )
            counts = {"new_count": 0, "draft_count": 0, "escalated_count": 0}
            receipts = []
            for row in rows:
                draft = int(row["draft"] and not row["has_delivery"])
                escalated = int(row["escalated"] and not row["has_delivery"])
                if row["is_new"] or draft or escalated:
                    counts["new_count"] += row["is_new"]
                    counts["draft_count"] += draft
                    counts["escalated_count"] += escalated
                    receipts.append((row["message_id"], draft, escalated))
            overdue = self._record_overdue(conn, subscription["job_floor"])
            if overdue:
                counts["overdue_count"] = overdue
            if not receipts and not overdue:
                return None
            # 计数标记与队列共用事务，入队失败后下一轮可重算，多个进程也不会重复入队。
            conn.executemany(
                """
                INSERT INTO mail_message_receipts(message_id,draft_counted,escalation_counted)
                VALUES (?,?,?) ON CONFLICT(message_id) DO UPDATE SET
                    draft_counted=MAX(draft_counted,excluded.draft_counted),
                    escalation_counted=MAX(escalation_counted,excluded.escalation_counted)
                """,
                receipts,
            )
            return self._queue_notification(
                conn, None, NotificationKind.MAIL_ACTIVITY.value, counts, self._now()
            )

    def _record_overdue(self, conn, floor: int) -> int:
        """同一次跟进只提醒一次。与通知入队共用事务，* 表示订阅前的历史原件。"""
        overdue = TicketStore.overdue_since(conn, floor, self._now_value())
        if not overdue:
            return 0
        cursor = conn.executemany(
            """
            INSERT INTO ticket_reminder_receipts(message_id,cycle_start) VALUES (?,?)
            ON CONFLICT(message_id) DO UPDATE SET cycle_start=excluded.cycle_start
            WHERE cycle_start <> '*' AND cycle_start <> excluded.cycle_start
            """,
            overdue,
        )
        return cursor.rowcount

    @staticmethod
    def _suppress_obsolete(conn, now, *, recovery_cutoff=None, sending_id=None):
        """核对告警当前状态，跳过已处理、已有更新或超过时限的历史通知。"""
        # 其他进程可能已提交 HTTP 请求，不抢占尚未到期的发送。领取者提交前可检查自己。
        conn.execute(
            """
            UPDATE alert_notifications AS n
            SET status='suppressed', next_attempt_at=NULL, lease_owner=NULL,
                lease_expires_at=NULL, error_code='obsolete_notification',
                error_summary='告警状态已变更或通知已过期，停止补发', updated_at=:now
            WHERE (n.status='pending'
                OR (n.status='failed' AND n.next_attempt_at IS NOT NULL)
                OR (n.status='sending' AND (n.lease_expires_at<=:now OR n.id=:sending_id
                    OR EXISTS (SELECT 1 FROM monitor_alerts a, mail_notification_subscription s
                               WHERE a.id=n.alert_id AND a.rowid<=s.alert_floor))))
              AND n.kind IN ('triggered','reminder','recovered')
              AND NOT EXISTS (
                SELECT 1 FROM monitor_alerts a WHERE a.id=n.alert_id
                    AND a.rowid>COALESCE((SELECT alert_floor FROM mail_notification_subscription),0)
                    AND (
                    (n.kind IN ('triggered','reminder') AND a.status='open'
                        AND NOT EXISTS (
                            SELECT 1 FROM alert_notifications newer
                            WHERE newer.alert_id=n.alert_id AND newer.rowid>n.rowid
                        ))
                    OR (n.kind='recovered' AND a.status='resolved'
                        AND (:cutoff IS NULL OR n.created_at>=:cutoff)
                        AND NOT EXISTS (
                            SELECT 1 FROM monitor_alerts newer
                            WHERE newer.rule_key=a.rule_key AND newer.rowid>a.rowid
                        ))
                )
              )
            """,
            {"now": now, "sending_id": sending_id, "cutoff": recovery_cutoff},
        )

    def claim_notifications(
        self,
        worker_id: str,
        limit: int = 20,
        lease_seconds: int = 60,
        *,
        notification_id: str | None = None,
        exclude_ids=(),
        include_tests: bool = True,
        recovery_window_minutes: int = 60,
    ) -> list[PendingNotification]:
        """批量领取到期通知并分配秒级租期，跳过失效项和本轮排除的编号。"""
        if not worker_id:
            raise ValueError("通知领取人不能为空")
        excluded = tuple(exclude_ids)
        placeholders = ",".join("?" for _ in excluded)
        skip = f"AND id NOT IN ({placeholders})" if excluded else ""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # 在拿到写锁之后再计算租约。等待其他事务期间，旧告警可能已被处理。
            current = self._now_value()
            now = self.timestamp(current)
            lease = self.timestamp(current + timedelta(seconds=max(1, int(lease_seconds))))
            cutoff = self.timestamp(
                current - timedelta(minutes=max(1, int(recovery_window_minutes)))
            )
            self._suppress_obsolete(conn, now, recovery_cutoff=cutoff)
            # 已提交请求但回执丢失，保留不确定结果供核实。只有提交前的领取可以被接管。
            conn.execute(
                """
                UPDATE alert_notifications SET status='failed', next_attempt_at=NULL,
                    lease_owner=NULL, lease_expires_at=NULL, updated_at=?,
                    error_code='delivery_unknown', error_summary='发送结果未知，已停止自动补发'
                WHERE status='dispatching' AND lease_expires_at<=?
                """,
                (now, now),
            )
            rows = conn.execute(
                f"""
                SELECT * FROM alert_notifications
                WHERE (
                    status='pending'
                    OR (status='failed' AND next_attempt_at IS NOT NULL AND next_attempt_at<=?)
                    OR (status='sending' AND lease_expires_at IS NOT NULL AND lease_expires_at<=?)
                )
                AND (next_attempt_at IS NULL OR next_attempt_at<=?)
                AND (? OR kind<>'test')
                AND (? IS NULL OR id=?) {skip}
                ORDER BY created_at, rowid
                """,
                (now, now, now, include_tests, notification_id, notification_id, *excluded),
            )
            claimed = []
            for row in rows:
                try:
                    payload = json.loads(row["payload_json"])
                    if not isinstance(payload, dict):
                        raise ValueError("通知内容格式错误")
                except (TypeError, ValueError, RecursionError):
                    # 保留损坏的记录，隔离单条异常，继续处理其余通知。
                    conn.execute(
                        """
                        UPDATE alert_notifications SET status='suppressed', updated_at=?,
                            lease_owner=NULL, lease_expires_at=NULL, next_attempt_at=NULL,
                            error_code='invalid_payload', error_summary='通知内容损坏，已停止补发'
                        WHERE id=?
                        """,
                        (now, row["id"]),
                    )
                    continue
                # 领取次数单调递增，兼容旧库。相同 worker 再次接管也不能复用旧令牌。
                token = int(row["attempt_count"]) + 1
                conn.execute(
                    """
                    UPDATE alert_notifications SET status='sending', lease_owner=?,
                        lease_expires_at=?, attempt_count=?, updated_at=?
                    WHERE id=?
                    """,
                    (worker_id, lease, token, now, row["id"]),
                )
                claimed.append(
                    PendingNotification(
                        id=row["id"],
                        alert_id=row["alert_id"],
                        kind=row["kind"],
                        payload=payload,
                        lease_owner=worker_id,
                        lease_token=token,
                        created_at=row["created_at"],
                    )
                )
                if len(claimed) >= min(100, max(1, int(limit))):
                    break
        # 旧的同步调用只传 id。仅兼容本线程最近一批、从未被接管的首次领取。
        self._legacy_claims.items = {
            item.id: (item.lease_owner, item.lease_token)
            for item in claimed
            if item.lease_token == 1
        }
        return claimed

    def claim_notification(
        self, notification_id: str, worker_id: str, lease_seconds: int = 60
    ) -> PendingNotification | None:
        """尝试单独领取指定通知，当前不可领取时返回 None。"""
        items = self.claim_notifications(
            worker_id, limit=1, lease_seconds=lease_seconds, notification_id=notification_id
        )
        return items[0] if items else None

    @staticmethod
    def _owns_notification(conn, notification_id, owner, token, now):
        """以领取人、尝试次数和到期时间核对当前发送权。"""
        return (
            conn.execute(
                """
            SELECT 1 FROM alert_notifications
            WHERE id=? AND status IN ('sending','dispatching') AND lease_owner=?
              AND attempt_count=? AND lease_expires_at>?
            """,
                (notification_id, owner, token, now),
            ).fetchone()
            is not None
        )

    def begin_dispatch(
        self, item: PendingNotification, *, recovery_window_minutes: int = 60
    ) -> bool:
        """发送前再校验告警和领取令牌，网络请求不占用数据库写锁。"""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._now_value()
            now = self.timestamp(current)
            cutoff = self.timestamp(
                current - timedelta(minutes=max(1, int(recovery_window_minutes)))
            )
            self._suppress_obsolete(conn, now, recovery_cutoff=cutoff, sending_id=item.id)
            return (
                conn.execute(
                    """
                UPDATE alert_notifications SET status='dispatching', updated_at=?
                WHERE id=? AND status='sending' AND lease_owner=?
                  AND attempt_count=? AND lease_expires_at>?
                """,
                    (now, item.id, item.lease_owner, item.lease_token, now),
                ).rowcount
                == 1
            )

    def complete_notification(
        self,
        notification_id: str,
        *,
        ok: bool,
        response_code: int | None = None,
        error_code: str = "",
        safe_summary: str = "",
        retry_delays_seconds=None,
        lease_owner: str | None = None,
        lease_token: int | None = None,
    ) -> bool:
        """仅为有效租约回写发送结果，按剩余间隔安排重试，失效回执返回 False。"""
        if lease_owner is None and lease_token is None:
            lease_owner, lease_token = getattr(self._legacy_claims, "items", {}).pop(
                notification_id, (None, None)
            )
        retry_delays = [max(1, int(value)) for value in (retry_delays_seconds or [])]
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._now_value()
            now = self.timestamp(current)
            # 检查和回写在同一写事务内完成，迟到的结果不能改动已发送或已移交的记录。
            if not self._owns_notification(conn, notification_id, lease_owner, lease_token, now):
                return False
            next_attempt = None
            status = NotificationStatus.SENT.value if ok else NotificationStatus.FAILED.value
            # 每个重试间隔只用一次。用尽后保留失败记录，下一轮不再自动领取。
            if not ok and lease_token <= len(retry_delays):
                next_attempt = self.timestamp(
                    current + timedelta(seconds=retry_delays[lease_token - 1])
                )
            conn.execute(
                """
                UPDATE alert_notifications SET status=?,
                    next_attempt_at=CASE WHEN kind='mail_activity'
                        AND error_code='subscription_disabled' THEN NULL ELSE ? END,
                    lease_owner=NULL, lease_expires_at=NULL, response_code=?,
                    error_code=?, error_summary=?, sent_at=?, updated_at=? WHERE id=?
                """,
                (
                    status,
                    next_attempt,
                    response_code,
                    str(error_code or "")[:100],
                    str(safe_summary or "")[:300],
                    now if ok else None,
                    now,
                    notification_id,
                ),
            )
            return True

    def notification_channel_status(self) -> dict:
        """取最近更新且未被抑制的通知结果，供工作台展示通道状态。"""
        with self._connect() as conn:
            row = conn.execute("""
                SELECT status, error_code, error_summary, updated_at
                FROM alert_notifications WHERE status<>'suppressed'
                ORDER BY updated_at DESC, id DESC LIMIT 1
            """).fetchone()
        return dict(row) if row else {}

    def cleanup(self, event_retention_days: int, notification_retention_days: int):
        """分别按保留天数删除过期健康事件和已发送或失败的通知，返回删除数量。"""
        now = self._now_value()
        event_cutoff = self.timestamp(now - timedelta(days=max(1, int(event_retention_days))))
        notification_cutoff = self.timestamp(
            now - timedelta(days=max(1, int(notification_retention_days)))
        )
        with self._connect() as conn:
            event_count = conn.execute(
                "DELETE FROM health_events WHERE occurred_at<?", (event_cutoff,)
            ).rowcount
            notification_count = conn.execute(
                """
                DELETE FROM alert_notifications
                WHERE created_at<? AND status IN ('sent','failed')
            """,
                (notification_cutoff,),
            ).rowcount
        return {"health_events": event_count, "notifications": notification_count}
