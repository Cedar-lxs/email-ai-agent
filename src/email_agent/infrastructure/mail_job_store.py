"""在 SQLite 事务中保存收件任务、处理事件和投递记录。"""

import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta

from email_agent.domain.mail_jobs import (
    DELIVERY_TRANSITIONS,
    JOB_TRANSITIONS,
    TERMINAL_JOB_STATUSES,
    DeliveryCancelledError,
    DeliveryStatus,
    JobLease,
    JobLeaseLostError,
    JobStatus,
    MailboxCursor,
    current_job_lease,
    require_transition,
)
from email_agent.domain.models import ParsedEmail
from email_agent.infrastructure.mail_filter_store import record_filtered
from email_agent.infrastructure.mail_scope import register_mail_scope
from email_agent.infrastructure.mail_sender import MailSender


class MailJobStore:
    """管理收件游标、任务领取和投递流水，在同一写事务里记录状态变更及其依据。"""

    def __init__(self, db, clock=None, *, prepared_lease_seconds: int = 600):
        """初始化任务队列和投递记录，允许单独配置 SMTP 连接及登录阶段的租期。"""
        # 与业务邮件共用同一数据库，任务操作按事务单独开连接。
        self.db = db
        # 用于计算重试时间、领取期限和清理截止时间的本地时钟。
        self.clock = clock or datetime.now
        # 绑定后限定收件账号，防止不同邮箱共用相同的 Message-ID。
        self.account = None
        # 绑定邮箱时设置的原件暂存区，用于校验和迁移文件路径。
        self.spool = None
        # 从登记待发送到允许提交 SMTP 的最长准备时间，至少一秒。
        self.prepared_lease = timedelta(seconds=max(1, int(prepared_lease_seconds)))
        self._init_schema()

    def bind_mailbox(self, account, spool):
        """业务表的主键只有 Message-ID，一份运行库只能服务一个邮箱。"""
        if not account or not account.strip():
            raise ValueError("邮箱账号不能为空")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            other = conn.execute(
                """
                SELECT 1 FROM app_settings WHERE key='mailbox_owner' AND value<>?
                UNION ALL SELECT 1 FROM mailbox_cursors WHERE account<>?
                UNION ALL SELECT 1 FROM mail_jobs WHERE account<>? LIMIT 1
                """,
                (account, account, account),
            ).fetchone()
            if other:
                raise ValueError("运行目录已关联其他邮箱，请为当前邮箱指定独立的运行目录")
            conn.execute(
                "INSERT OR IGNORE INTO app_settings (key,value,updated_at) VALUES ('mailbox_owner',?,?)",
                (account, self._now()),
            )
        self.account = account
        self.spool = spool
        self._migrate_raw_paths()

    def _migrate_raw_paths(self):
        """旧库只重定位到当前暂存目录内摘要一致的文件，不读取旧目录的内容。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id,raw_path,raw_sha256 FROM mail_jobs WHERE account=? AND raw_path<>''",
                (self.account,),
            ).fetchall()
            for row in rows:
                try:
                    key = self.spool.migration_key(row["raw_path"], row["raw_sha256"])
                except (ValueError, OSError, RuntimeError):
                    # 原件缺失时保持旧引用，供人工核实。清理器也不得删除未核实文件。
                    continue
                if key != row["raw_path"]:
                    conn.execute(
                        "UPDATE mail_jobs SET raw_path=? WHERE id=? AND raw_path=?",
                        (key, row["id"], row["raw_path"]),
                    )

    @staticmethod
    def timestamp(value: datetime) -> str:
        """将时间序列化到微秒，统一数据库中按文本比较的时间格式。"""
        return value.strftime("%Y-%m-%d %H:%M:%S.%f")

    def _now(self) -> str:
        """按任务表的时间格式读取当前本地时间。"""
        return self.timestamp(self.clock())

    @contextmanager
    def _connect(self):
        """在独立连接上启用外键检查，正常退出时提交，异常时回滚。"""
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
        """初始化收件任务、IMAP 补偿操作、投递记录及其审计事件。"""
        with self._connect() as conn:
            # 同一账号和文件夹内，uid_validity 标识本批 UID 的有效范围，last_scanned_uid 记录扫描进度。
            # lease_owner 与 lease_expires_at 一起标识当前领取人及其操作期限。
            # business_message_id 关联原件，email_message_id 标识外发回复，supersedes_id 指向被替代的投递。
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS mailbox_cursors (
                    account TEXT NOT NULL,
                    folder TEXT NOT NULL,
                    uid_validity TEXT NOT NULL,
                    last_scanned_uid INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (account, folder)
                );
                CREATE TABLE IF NOT EXISTS mail_jobs (
                    id TEXT PRIMARY KEY,
                    account TEXT NOT NULL,
                    folder TEXT NOT NULL,
                    uid_validity TEXT NOT NULL,
                    imap_uid INTEGER NOT NULL,
                    message_id TEXT NOT NULL,
                    raw_path TEXT NOT NULL,
                    raw_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT,
                    lease_owner TEXT,
                    lease_expires_at TEXT,
                    last_error_code TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT '',
                    seen_at TEXT,
                    seen_result TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT,
                    UNIQUE (account, folder, uid_validity, imap_uid)
                );
                CREATE INDEX IF NOT EXISTS ix_mail_jobs_status_due
                    ON mail_jobs(status, next_attempt_at, created_at);
                CREATE INDEX IF NOT EXISTS ix_mail_jobs_message_id
                    ON mail_jobs(message_id);
                CREATE TABLE IF NOT EXISTS imap_retries (
                    account TEXT NOT NULL,
                    folder TEXT NOT NULL,
                    uid_validity TEXT NOT NULL,
                    imap_uid INTEGER NOT NULL,
                    operation TEXT NOT NULL,
                    attempts INTEGER NOT NULL,
                    retry_at TEXT NOT NULL,
                    PRIMARY KEY (account, folder, uid_validity, imap_uid, operation)
                );
                CREATE INDEX IF NOT EXISTS ix_imap_retries_due
                    ON imap_retries(account, folder, uid_validity, operation, retry_at);
                CREATE TABLE IF NOT EXISTS outbound_deliveries (
                    id TEXT PRIMARY KEY,
                    job_id TEXT,
                    business_message_id TEXT NOT NULL,
                    email_message_id TEXT NOT NULL UNIQUE,
                    recipient TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    body TEXT NOT NULL,
                    in_reply_to TEXT NOT NULL DEFAULT '',
                    body_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL,
                    smtp_response TEXT NOT NULL DEFAULT '',
                    created_by TEXT NOT NULL,
                    supersedes_id TEXT,
                    lease_expires_at TEXT,
                    started_at TEXT,
                    completed_at TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES mail_jobs(id),
                    FOREIGN KEY(supersedes_id) REFERENCES outbound_deliveries(id)
                );
                CREATE INDEX IF NOT EXISTS ix_deliveries_job
                    ON outbound_deliveries(job_id, created_at);
                CREATE INDEX IF NOT EXISTS ix_deliveries_message
                    ON outbound_deliveries(business_message_id, created_at);
                CREATE INDEX IF NOT EXISTS ix_prepared_expiry
                    ON outbound_deliveries(lease_expires_at, created_at) WHERE status='prepared';
                CREATE UNIQUE INDEX IF NOT EXISTS uq_active_business_delivery
                    ON outbound_deliveries(business_message_id)
                    WHERE status IN ('prepared', 'sending', 'uncertain');
                CREATE TABLE IF NOT EXISTS mail_job_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT,
                    delivery_id TEXT,
                    event_type TEXT NOT NULL,
                    from_status TEXT NOT NULL DEFAULT '',
                    to_status TEXT NOT NULL DEFAULT '',
                    actor TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES mail_jobs(id),
                    FOREIGN KEY(delivery_id) REFERENCES outbound_deliveries(id)
                );
                CREATE INDEX IF NOT EXISTS ix_job_events_job
                    ON mail_job_events(job_id, id);
            """)
            conn.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(mail_jobs)")}
            if "received_at" not in columns:
                conn.execute(
                    "ALTER TABLE mail_jobs ADD COLUMN received_at TEXT NOT NULL DEFAULT ''"
                )
            if "seen_hold" not in columns:
                conn.execute(
                    "ALTER TABLE mail_jobs ADD COLUMN seen_hold INTEGER NOT NULL DEFAULT 0"
                )

    def _append_event(
        self,
        conn,
        job_id,
        event_type,
        from_status="",
        to_status="",
        actor="",
        reason="",
        delivery_id=None,
        metadata=None,
    ):
        """在调用方事务中追加事件，关联任务、投递、操作人及状态变更原因。"""
        conn.execute(
            """
            INSERT INTO mail_job_events
                (job_id, delivery_id, event_type, from_status, to_status,
                 actor, reason, metadata_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
            (
                job_id,
                delivery_id,
                event_type,
                str(from_status or ""),
                str(to_status or ""),
                actor or "",
                str(reason or "")[:1000],
                json.dumps(metadata or {}, ensure_ascii=False),
                self._now(),
            ),
        )

    def get_cursor(self, account: str, folder: str):
        """读取指定邮箱文件夹的扫描进度，首次扫描前返回 None。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM mailbox_cursors WHERE account=? AND folder=?",
                (account, folder),
            ).fetchone()
        if not row:
            return None
        return MailboxCursor(
            row["account"], row["folder"], row["uid_validity"], int(row["last_scanned_uid"])
        )

    def reset_cursor(self, account: str, folder: str, uid_validity: str):
        """将文件夹切换到指定 UIDVALIDITY，并将已扫描 UID 归零。"""
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO mailbox_cursors
                    (account, folder, uid_validity, last_scanned_uid, updated_at)
                VALUES (?, ?, ?, 0, ?)
                ON CONFLICT(account, folder) DO UPDATE SET
                    uid_validity=excluded.uid_validity,
                    last_scanned_uid=0,
                    updated_at=excluded.updated_at
            """,
                (account, folder, uid_validity, now),
            )

    def advance_cursor(self, account: str, folder: str, uid_validity: str, uid: int):
        """在独立写事务中登记本轮已扫描的 UID。"""
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._advance_cursor(conn, account, folder, uid_validity, uid, now)

    @staticmethod
    def _advance_cursor(conn, account, folder, uid_validity, uid, now):
        """在调用方事务中更新游标，便于与任务或补拉记录一同提交。"""
        # 同一 UIDVALIDITY 下游标只能前进。邮箱重建后 UID 可能复用，旧游标随之失效。
        conn.execute(
            """
            INSERT INTO mailbox_cursors
                (account, folder, uid_validity, last_scanned_uid, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(account, folder) DO UPDATE SET
                uid_validity=excluded.uid_validity,
                last_scanned_uid=CASE
                    WHEN mailbox_cursors.uid_validity=excluded.uid_validity
                    THEN MAX(mailbox_cursors.last_scanned_uid, excluded.last_scanned_uid)
                    ELSE excluded.last_scanned_uid
                END,
                updated_at=excluded.updated_at
        """,
            (account, folder, uid_validity, int(uid), now),
        )

    def defer_uid(self, account, folder, uid_validity, uid, operation):
        """先持久化单封失败的补拉凭据，再在同一事务内越过它。"""
        if operation not in {"fetch", "seen"}:
            raise ValueError("未知 IMAP 操作")
        key = (account, folder, str(uid_validity), int(uid))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT attempts FROM imap_retries
                   WHERE account=? AND folder=? AND uid_validity=? AND imap_uid=? AND operation=?""",
                (*key, operation),
            ).fetchone()
            attempts = row["attempts"] + 1 if row else 1
            delay = (60, 300, 1800, 3600)[min(attempts - 1, 3)]
            retry_at = self.timestamp(self.clock() + timedelta(seconds=delay))
            conn.execute(
                "INSERT OR REPLACE INTO imap_retries VALUES (?,?,?,?,?,?,?)",
                (*key, operation, attempts, retry_at),
            )
            if operation == "fetch":
                self._advance_cursor(conn, *key, self._now())

    def due_fetch_uids(self, account, folder, uid_validity, limit):
        """按重试时间取出当前 UIDVALIDITY 下到期的补拉编号。"""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT imap_uid FROM imap_retries
                   WHERE account=? AND folder=? AND uid_validity=? AND operation='fetch'
                     AND retry_at<=?
                   ORDER BY retry_at, imap_uid LIMIT ?""",
                (account, folder, uid_validity, self._now(), limit),
            ).fetchall()
        return [row["imap_uid"] for row in rows]

    def record_discovery(
        self,
        *,
        job_id,
        account,
        folder,
        uid_validity,
        imap_uid,
        message_id,
        raw_path,
        raw_sha256,
        received_at="",
    ):
        """按邮箱、文件夹、UIDVALIDITY 和 UID 去重，返回任务记录和是否首次入队。"""
        now = self._now()
        if self.account is not None and (account != self.account or folder != "INBOX"):
            raise ValueError("收件任务不属于当前邮箱或文件夹")
        if self.spool is not None:
            raw_path = self.spool.storage_key(raw_path)
        # 任务登记与游标推进在同一事务内提交，防止游标越过尚未入队的邮件。
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                """
                SELECT * FROM mail_jobs
                WHERE account=? AND folder=? AND uid_validity=? AND imap_uid=?
            """,
                (account, folder, uid_validity, int(imap_uid)),
            ).fetchone()
            created = existing is None
            if created:
                conn.execute(
                    """
                    INSERT INTO mail_jobs
                        (id, account, folder, uid_validity, imap_uid, message_id,
                         raw_path, raw_sha256, status, created_at, updated_at, received_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    (
                        job_id,
                        account,
                        folder,
                        uid_validity,
                        int(imap_uid),
                        message_id,
                        raw_path,
                        raw_sha256,
                        JobStatus.PENDING.value,
                        now,
                        now,
                        received_at,
                    ),
                )
                self._append_event(
                    conn,
                    job_id,
                    "discovered",
                    "",
                    JobStatus.PENDING.value,
                    metadata={"imap_uid": int(imap_uid), "uid_validity": uid_validity},
                )
            self._advance_cursor(conn, account, folder, uid_validity, imap_uid, now)
            conn.execute(
                """DELETE FROM imap_retries WHERE account=? AND folder=? AND uid_validity=?
                   AND imap_uid=? AND operation='fetch'""",
                (account, folder, uid_validity, imap_uid),
            )
            row_id = job_id if created else existing["id"]
            row = conn.execute("SELECT * FROM mail_jobs WHERE id=?", (row_id,)).fetchone()
        return row, created

    def get_job(self, job_id: str):
        """按队列任务编号查询处理记录，未找到时返回 None。"""
        with self._connect() as conn:
            return conn.execute("SELECT * FROM mail_jobs WHERE id=?", (job_id,)).fetchone()

    def get_delivery(self, delivery_id: str):
        """按投递编号读取冻结的回复内容和发送状态。"""
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM outbound_deliveries WHERE id=?", (delivery_id,)
            ).fetchone()

    def require_delivery(self, delivery_id: str, expected=None):
        """获取投递并可选地核对预期状态，撤销或结果未知时阻止继续操作。"""
        row = self.get_delivery(delivery_id)
        if not row:
            raise KeyError(delivery_id)
        if expected is not None:
            expected_value = (
                expected.value if isinstance(expected, DeliveryStatus) else str(expected)
            )
            if row["status"] != expected_value:
                if row["status"] == DeliveryStatus.CANCELLED.value:
                    raise DeliveryCancelledError("投递状态已撤销，请刷新后核对邮件")
                if row["status"] == DeliveryStatus.UNCERTAIN.value:
                    raise ValueError("投递结果未知，必须先由人工确认")
                raise ValueError(f"投递状态不是 {expected_value}，而是 {row['status']}")
        return row

    def get_events(self, job_id: str):
        """按写入顺序列出指定任务的全部审计事件。"""
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM mail_job_events WHERE job_id=? ORDER BY id", (job_id,)
            ).fetchall()

    def count_jobs(self):
        """统计队列中所有任务，包含已经办结的记录。"""
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM mail_jobs").fetchone()[0]

    def list_jobs(self, statuses, page: int = 1, page_size: int = 20):
        """按状态分页查询任务，最久未更新的优先，每页最多 100 条。"""
        values = tuple(
            status.value if isinstance(status, JobStatus) else str(status) for status in statuses
        )
        if not values:
            raise ValueError("任务状态不能为空")
        known = {status.value for status in JobStatus}
        if not set(values) <= known:
            raise ValueError("包含无效的任务状态")
        page = max(1, int(page))
        page_size = min(100, max(1, int(page_size)))
        placeholders = ",".join("?" for _ in values)
        offset = (page - 1) * page_size
        with self._connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM mail_jobs WHERE status IN ({placeholders})",
                values,
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT j.*, p.subject AS subject, p.sender AS sender
                FROM mail_jobs AS j
                LEFT JOIN processed_emails AS p ON p.message_id=j.message_id
                WHERE j.status IN ({placeholders})
                ORDER BY j.updated_at, j.created_at, j.id LIMIT ? OFFSET ?
            """,
                (*values, page_size, offset),
            ).fetchall()
        return {
            "jobs": [dict(row) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    def get_job_detail(self, job_id: str):
        """汇总任务、邮件摘要、历次投递及事件，任务不存在时返回 None。"""
        with self._connect() as conn:
            job = conn.execute(
                """
                SELECT j.*, p.subject AS subject, p.sender AS sender
                FROM mail_jobs AS j
                LEFT JOIN processed_emails AS p ON p.message_id=j.message_id
                WHERE j.id=?
            """,
                (job_id,),
            ).fetchone()
            if not job:
                return None
            deliveries = conn.execute(
                """
                SELECT * FROM outbound_deliveries
                WHERE job_id=? ORDER BY created_at, id
            """,
                (job_id,),
            ).fetchall()
            events = conn.execute(
                """
                SELECT * FROM mail_job_events
                WHERE job_id=? ORDER BY id
            """,
                (job_id,),
            ).fetchall()
        return {
            "job": dict(job),
            "deliveries": [dict(row) for row in deliveries],
            "events": [dict(row) for row in events],
        }

    def get_operation_counts(self):
        """统计待重试、死信及待确认任务，并返回其中最早的更新时间。"""
        attention = (
            JobStatus.RETRY_WAIT.value,
            JobStatus.DEAD_LETTER.value,
            JobStatus.AWAITING_CONFIRMATION.value,
        )
        with self._connect() as conn:
            rows = conn.execute("""
                SELECT status, COUNT(*) AS count FROM mail_jobs
                WHERE status IN ('retry_wait','dead_letter','awaiting_confirmation')
                GROUP BY status
            """).fetchall()
            oldest = conn.execute("""
                SELECT MIN(updated_at) FROM mail_jobs
                WHERE status IN ('retry_wait','dead_letter','awaiting_confirmation')
            """).fetchone()[0]
        result = {status: 0 for status in attention}
        result.update({row["status"]: int(row["count"]) for row in rows})
        result["total_attention"] = sum(result[status] for status in attention)
        result["oldest_attention_at"] = oldest
        return result

    def get_monitoring_counts(self, now=None):
        """为监控提供死信数、待确认数及最早待确认任务的等待分钟数。"""
        now_value = now or self.clock()
        with self._connect() as conn:
            rows = conn.execute("""
                SELECT status, COUNT(*) AS count FROM mail_jobs
                WHERE status IN ('dead_letter','awaiting_confirmation')
                GROUP BY status
            """).fetchall()
            oldest = conn.execute("""
                SELECT MIN(updated_at) FROM mail_jobs
                WHERE status='awaiting_confirmation'
            """).fetchone()[0]
        counts = {row["status"]: int(row["count"]) for row in rows}
        oldest_minutes = None
        if oldest:
            oldest_value = datetime.strptime(oldest, "%Y-%m-%d %H:%M:%S.%f")
            oldest_minutes = max(0, int((now_value - oldest_value).total_seconds() // 60))
        return {
            "dead_letter_count": counts.get(JobStatus.DEAD_LETTER.value, 0),
            "awaiting_confirmation_count": counts.get(JobStatus.AWAITING_CONFIRMATION.value, 0),
            "oldest_awaiting_minutes": oldest_minutes,
        }

    @staticmethod
    def _require_operator(actor: str, reason: str):
        """校验人工操作的署名和原因，原因去除首尾空白后须为 3 至 500 字符。"""
        if not str(actor).strip():
            raise ValueError("操作人不能为空")
        if not 3 <= len(str(reason).strip()) <= 500:
            raise ValueError("操作原因长度必须为 3-500 个字符")

    def requeue_dead_letter(self, job_id: str, actor: str, reason: str):
        """将死信重新放入待处理队列，清零尝试次数并保留人工操作记录。"""
        self._require_operator(actor, reason)
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM mail_jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                raise KeyError(job_id)
            if row["status"] != JobStatus.DEAD_LETTER.value:
                raise ValueError("任务状态不是 dead_letter，不能重试")
            require_transition(row["status"], JobStatus.PENDING.value, JOB_TRANSITIONS)
            conn.execute(
                """
                UPDATE mail_jobs SET status=?, attempt_count=0, next_attempt_at=NULL,
                    lease_owner=NULL, lease_expires_at=NULL, last_error_code='',
                    last_error='', finished_at=NULL, updated_at=? WHERE id=?
            """,
                (JobStatus.PENDING.value, now, job_id),
            )
            self._append_event(
                conn,
                job_id,
                "dead_letter_requeued",
                row["status"],
                JobStatus.PENDING.value,
                actor,
                reason,
            )
            return conn.execute("SELECT * FROM mail_jobs WHERE id=?", (job_id,)).fetchone()

    def escalate_job(self, job_id: str, actor: str, reason: str):
        """将异常任务转人工，投递结果尚未确认的只记录转交事件。"""
        self._require_operator(actor, reason)
        allowed = {
            JobStatus.RETRY_WAIT.value,
            JobStatus.DEAD_LETTER.value,
            JobStatus.AWAITING_CONFIRMATION.value,
        }
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM mail_jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                raise KeyError(job_id)
            if row["status"] not in allowed:
                raise ValueError(f"任务状态 {row['status']} 不能转人工")
            # 转交不能覆盖已回复的客户记录，也不能把未确认投递移出核对队列。
            if row["status"] == JobStatus.AWAITING_CONFIRMATION.value:
                self._append_event(
                    conn, job_id, "operator_escalated", row["status"], row["status"], actor, reason
                )
                return row
            if not row["message_id"]:
                raise ValueError("缺少邮件标识，保留异常任务")
            # 解析失败和老版本遗留的任务可能没有业务行，在同一事务中补齐最小工单。
            conn.execute(
                """INSERT INTO processed_emails
                       (message_id,subject,sender,received_at,first_processed_at,status,original_body)
                   VALUES (?,?,'',?,?,'pending',?)
                   ON CONFLICT(message_id) DO NOTHING""",
                (
                    row["message_id"],
                    f"待核实原件 · UID {row['imap_uid']}",
                    row["received_at"] or row["created_at"],
                    now,
                    "尚未解析邮件正文，请下载原始邮件或在原邮箱核对。",
                ),
            )
            require_transition(row["status"], JobStatus.ESCALATED.value, JOB_TRANSITIONS)
            conn.execute(
                """
                UPDATE mail_jobs SET status=?, next_attempt_at=NULL,
                    lease_owner=NULL, lease_expires_at=NULL, updated_at=?, finished_at=?
                WHERE id=?
            """,
                (JobStatus.ESCALATED.value, now, now, job_id),
            )
            updated = conn.execute(
                """
                UPDATE processed_emails SET status='escalated', notes=?
                WHERE message_id=? AND status IN ('pending','failed','retry','escalated')
            """,
                (f"人工转交: {reason}"[:1000], row["message_id"]),
            )
            if updated.rowcount != 1:
                raise ValueError("关联工单状态已变化，暂不转交，请先核实原件")
            self._append_event(
                conn,
                job_id,
                "operator_escalated",
                row["status"],
                JobStatus.ESCALATED.value,
                actor,
                reason,
            )
            return conn.execute("SELECT * FROM mail_jobs WHERE id=?", (job_id,)).fetchone()

    def find_jobs_by_message_id(self, message_id: str):
        """按时间列出同一原件关联的所有任务，包括重复收取的副本。"""
        with self._connect() as conn:
            return conn.execute(
                """
                SELECT * FROM mail_jobs WHERE message_id=? ORDER BY created_at, imap_uid
            """,
                (message_id,),
            ).fetchall()

    @staticmethod
    def review_version(mail, body: str | None = None) -> str:
        """旧草稿可能直接在文件中编辑，版本必须反映审核人实际看到的正文。"""
        fields = ("message_id", "sender", "subject", "draft_path", "draft_text", "status")
        values = [mail[name] for name in fields]
        values.append(MailSender.draft_body(mail) if body is None else body)
        return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode("utf-8")).hexdigest()

    @classmethod
    def _require_review(cls, conn, message_id, version):
        """仅放行仍待审核、没有阻塞投递且符合所传版本的草稿。"""
        # 必须在写事务内复查投递状态和版本，页面加载时的判断不能阻止另一窗口抢先提交。
        row = conn.execute(
            "SELECT * FROM processed_emails WHERE message_id=?", (message_id,)
        ).fetchone()
        if not row or row["status"] != "draft_ready":
            raise ValueError("草稿已处理或删除，请刷新邮件状态")
        if conn.execute(
            """
            SELECT 1 FROM outbound_deliveries WHERE business_message_id=?
                AND status IN ('prepared','sending','uncertain','accepted')
            """,
            (message_id,),
        ).fetchone():
            raise ValueError("已登记投递，请刷新后核对发送状态")
        if version is not None and version != cls.review_version(row):
            raise ValueError("草稿已被修改，请刷新后重新审核")
        return row

    def save_review_edit(self, message_id: str, version: str, body: str, path: str) -> str:
        """将人工修改的正文和文件路径写入业务库，返回本次保存后的版本。"""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._require_review(conn, message_id, version)
            conn.execute(
                """
                UPDATE processed_emails SET draft_text=?, draft_path=?, notes='人工已编辑'
                WHERE message_id=?
                """,
                (body, path, message_id),
            )
            # 返回本次提交的版本，避免提交后再查询时误取另一窗口的新版本。
            return self.review_version(dict(row, draft_text=body, draft_path=path), body)

    def reject_review(self, message_id: str, reason: str, version: str | None, actor: str = "cli"):
        """驳回人工重新起草的回复时退回原工单，其他草稿按原有拒绝流程处理。"""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._require_review(conn, message_id, version)
            decision = self.db.parse_decision_trace(row)
            draft = decision.get("manual_draft")
            if isinstance(draft, dict):
                now = self._now()
                draft["returned_at"] = now  # 驳回时刻也用于使上一轮起草版本失效。
                draft["returned_by"] = actor  # 驳回人来自当前审核会话。
                # 不删除原人工工单，重新显示原来的负责人、处理进度及历史备注。
                conn.execute(
                    """UPDATE processed_emails SET status='escalated',notes=?,decision_trace=?,
                       draft_text=NULL,draft_path=NULL WHERE message_id=?""",
                    (
                        f"草稿退回人工：{reason}",
                        json.dumps(decision, ensure_ascii=False),
                        message_id,
                    ),
                )
                jobs = conn.execute(
                    "SELECT id FROM mail_jobs WHERE message_id=? AND status='draft_ready'",
                    (message_id,),
                ).fetchall()
                for job in jobs:
                    require_transition("draft_ready", "escalated", JOB_TRANSITIONS)
                    conn.execute(
                        "UPDATE mail_jobs SET status='escalated',updated_at=? WHERE id=?",
                        (now, job["id"]),
                    )
                    self._append_event(
                        conn,
                        job["id"],
                        "operator_draft_returned",
                        "draft_ready",
                        "escalated",
                        actor,
                        reason,
                    )
                return "escalated"
            conn.execute(
                "UPDATE processed_emails SET status='rejected', notes=? WHERE message_id=?",
                (reason, message_id),
            )
            return "rejected"

    def delete_reviews(self, message_ids, version, *, draft_only):
        """批量删除先整批校验，任何一封正在投递则保留整批。投递账本始终保留。"""
        rows = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for message_id in dict.fromkeys(message_ids):
                row = conn.execute(
                    "SELECT message_id, status, draft_path FROM processed_emails WHERE message_id=?",
                    (message_id,),
                ).fetchone()
                if not row:
                    if version is not None:
                        raise ValueError("草稿已删除，请刷新邮件状态")
                    continue
                # 兼容原有后台清理已办结记录的入口。审核页面只能删除未投递草稿。
                if draft_only or row["status"] != "replied" or version is not None:
                    self._require_review(conn, message_id, version)
                rows.append(row)
            params = [(row["message_id"],) for row in rows]
            conn.executemany("DELETE FROM conversation_history WHERE message_id=?", params)
            conn.executemany("DELETE FROM processed_emails WHERE message_id=?", params)
        return rows

    def ensure_review_job(self, message_id: str, account: str, actor: str):
        """优先复用待确认投递关联的任务，缺少任务时为旧版草稿补建审核记录。"""
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # 同一邮件可能对应多个任务，优先返回待确认的投递，避免审核时重复发信。
            row = conn.execute(
                """
                SELECT * FROM mail_jobs WHERE message_id=?
                ORDER BY CASE status
                    WHEN 'awaiting_confirmation' THEN 0
                    WHEN 'draft_ready' THEN 1
                    ELSE 2
                END, created_at DESC, id DESC
                LIMIT 1
            """,
                (message_id,),
            ).fetchone()
            if row:
                if row["account"] != account:
                    raise ValueError("草稿不属于当前邮箱，请切回原账号处理")
                return row

            # 历史草稿缺少 IMAP 来源，用独立文件夹和负数 UID 补登记，避免占用真实邮箱的编号。
            folder = "__manual_review__"
            uid_validity = "legacy"
            imap_uid = conn.execute(
                """
                SELECT COALESCE(MIN(imap_uid), 0) - 1 FROM mail_jobs
                WHERE account=? AND folder=? AND uid_validity=?
            """,
                (account, folder, uid_validity),
            ).fetchone()[0]
            job_id = uuid.uuid4().hex
            conn.execute(
                """
                INSERT INTO mail_jobs
                    (id, account, folder, uid_validity, imap_uid, message_id,
                     raw_path, raw_sha256, status, seen_at, seen_result,
                     created_at, updated_at, finished_at)
                VALUES (?, ?, ?, ?, ?, ?, '', '', ?, ?, 'manual_review', ?, ?, ?)
            """,
                (
                    job_id,
                    account,
                    folder,
                    uid_validity,
                    imap_uid,
                    message_id,
                    JobStatus.DRAFT_READY.value,
                    now,
                    now,
                    now,
                    now,
                ),
            )
            self._append_event(
                conn,
                job_id,
                "manual_review_job_created",
                "",
                JobStatus.DRAFT_READY.value,
                actor,
                reason="历史草稿进入可靠投递流程",
            )
            return conn.execute("SELECT * FROM mail_jobs WHERE id=?", (job_id,)).fetchone()

    def restore_draft_after_safe_failure(self, job_id: str, actor: str, reason: str):
        """在确认邮件未提交给 SMTP 后释放任务租约，交回人工审核。"""
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM mail_jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                raise KeyError(job_id)
            require_transition(row["status"], JobStatus.DRAFT_READY.value, JOB_TRANSITIONS)
            conn.execute(
                """
                UPDATE mail_jobs SET status=?, lease_owner=NULL, lease_expires_at=NULL,
                    updated_at=?, finished_at=? WHERE id=?
            """,
                (JobStatus.DRAFT_READY.value, now, now, job_id),
            )
            self._append_event(
                conn,
                job_id,
                "draft_send_failed_safe",
                row["status"],
                JobStatus.DRAFT_READY.value,
                actor,
                reason,
            )

    def jobs_ready_to_mark_seen(self, *, account=None, folder="INBOX", limit=20):
        """筛选处理已结束且允许同步已读的任务，跳过尚未到重试时间的记录。"""
        # 未解决的死信仍在人工处置队列，不能从收件箱的未读列表中隐去。
        # 跳过的平台通知和广告也不写回已读标记，收件游标和任务唯一键负责去重。
        with self._connect() as conn:
            return conn.execute(
                """
                SELECT j.* FROM mail_jobs j LEFT JOIN imap_retries r
                  ON r.account=j.account AND r.folder=j.folder AND r.uid_validity=j.uid_validity
                 AND r.imap_uid=j.imap_uid AND r.operation='seen'
                WHERE j.status IN ('draft_ready','escalated','sent','skipped_stale','duplicate')
                  AND j.seen_hold=0
                  AND j.seen_at IS NULL AND j.folder=? AND (? IS NULL OR j.account=?)
                  AND (r.retry_at IS NULL OR r.retry_at<=?)
                ORDER BY COALESCE(r.retry_at,j.created_at), j.imap_uid LIMIT ?
                """,
                (folder, account or self.account, account or self.account, self._now(), limit),
            ).fetchall()

    def record_seen(self, job_id: str, result: str):
        """保存已读同步结果，清除对应的 IMAP 重试记录并追加事件。"""
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM mail_jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                raise KeyError(job_id)
            conn.execute(
                """
                UPDATE mail_jobs SET seen_at=?, seen_result=?, updated_at=? WHERE id=?
            """,
                (now, str(result)[:100], now, job_id),
            )
            conn.execute(
                """DELETE FROM imap_retries WHERE account=? AND folder=? AND uid_validity=?
                   AND imap_uid=? AND operation='seen'""",
                (row["account"], row["folder"], row["uid_validity"], row["imap_uid"]),
            )
            self._append_event(
                conn,
                job_id,
                "imap_seen_synced",
                row["status"],
                row["status"],
                reason=result,
            )

    def referenced_raw_paths(self) -> set[str]:
        """汇总仍被任务引用的非空原件路径，供清理孤立文件时排除。"""
        with self._connect() as conn:
            rows = conn.execute("SELECT raw_path FROM mail_jobs WHERE raw_path != ''").fetchall()
        return {row["raw_path"] for row in rows}

    def spool_cleanup_candidates(self, retention_days: int):
        """根据保留天数筛选已办结且允许清理原件的任务。"""
        cutoff = self.timestamp(self.clock() - timedelta(days=max(0, int(retention_days))))
        # 草稿和转人工记录可能尚未办结，原件还是复核历史收件地址的唯一依据。
        with self._connect() as conn:
            return conn.execute(
                """
                SELECT j.* FROM mail_jobs j
                WHERE (j.status IN ('sent','skipped_stale','skipped_promotion','duplicate') OR (
                    j.status IN ('draft_ready','escalated') AND EXISTS (
                        SELECT 1 FROM processed_emails p
                        WHERE p.message_id=j.message_id AND p.status IN ('replied','rejected','skipped_self')
                    )
                ))
                  AND j.raw_path != '' AND j.updated_at<=?
                ORDER BY j.updated_at
            """,
                (cutoff,),
            ).fetchall()

    def record_raw_pruned(self, job_id: str):
        """原件清理后解除任务与文件路径的关联，保留操作记录。"""
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM mail_jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                raise KeyError(job_id)
            conn.execute(
                "UPDATE mail_jobs SET raw_path='', updated_at=? WHERE id=?",
                (now, job_id),
            )
            self._append_event(
                conn,
                job_id,
                "raw_mail_pruned",
                row["status"],
                row["status"],
            )

    def get_active_delivery_for_message(self, business_message_id: str):
        """查找会阻止同一原件再次投递的最新记录，包含已接受的投递。"""
        with self._connect() as conn:
            return conn.execute(
                """
                SELECT * FROM outbound_deliveries
                WHERE business_message_id=?
                  AND status IN ('prepared','sending','uncertain','accepted')
                ORDER BY created_at DESC LIMIT 1
            """,
                (business_message_id,),
            ).fetchone()

    def claim_next(
        self,
        worker_id: str,
        lease_seconds: int,
        *,
        lease_owner=None,
        exclude_ids=(),
        account=None,
        folder="INBOX",
    ):
        """领取最早可处理的任务，登记租约并增加尝试次数，无可领任务时返回 None。"""
        # 即使前面的处理耗时超过重试间隔，同一批也只尝试每封邮件一次。
        excluded = tuple(exclude_ids)
        placeholders = ",".join("?" for _ in excluded)
        skip = f"AND id NOT IN ({placeholders})" if excluded else ""
        with self._connect() as conn:
            # 查询前取得写锁，确保选取任务和登记租约时不会被其他进程抢先领取。
            conn.execute("BEGIN IMMEDIATE")
            now_value = self.clock()
            now = self.timestamp(now_value)
            lease = self.timestamp(now_value + timedelta(seconds=lease_seconds))
            row = conn.execute(
                f"""
                SELECT * FROM mail_jobs
                WHERE (status=? OR (status=? AND next_attempt_at<=?))
                  AND folder=? AND (? IS NULL OR account=?) {skip}
                ORDER BY created_at, imap_uid LIMIT 1
            """,
                (
                    JobStatus.PENDING.value,
                    JobStatus.RETRY_WAIT.value,
                    now,
                    folder,
                    account or self.account,
                    account or self.account,
                    *excluded,
                ),
            ).fetchone()
            if not row:
                return None
            updated = conn.execute(
                """
                UPDATE mail_jobs SET status=?, lease_owner=?, lease_expires_at=?,
                    attempt_count=attempt_count+1, updated_at=?
                WHERE id=? AND status=?
            """,
                (
                    JobStatus.PROCESSING.value,
                    lease_owner or worker_id,
                    lease,
                    now,
                    row["id"],
                    row["status"],
                ),
            )
            if updated.rowcount != 1:
                return None
            self._append_event(
                conn,
                row["id"],
                "claimed",
                row["status"],
                JobStatus.PROCESSING.value,
                worker_id,
            )
            return conn.execute("SELECT * FROM mail_jobs WHERE id=?", (row["id"],)).fetchone()

    def processing_lease(self, job) -> JobLease:
        """从领取结果构造凭证，供后续业务写入校验处理权。"""
        return JobLease(job["id"], job["lease_owner"], self._assert_processing_owner)

    def _assert_processing_owner(self, conn, job_id: str, owner: str) -> None:
        """在指定连接上检查处理权，任务转交或租约过期时拒绝写入。"""
        # 使用业务写入持有的同一连接，避免通过检查后又被其他进程抢先回收。
        valid = conn.execute(
            """
            SELECT 1 FROM mail_jobs WHERE id=? AND status='processing'
                AND lease_owner=? AND lease_expires_at>?
        """,
            (job_id, owner, self._now()),
        ).fetchone()
        if not valid:
            raise JobLeaseLostError("任务已过期或已转交，停止处理本轮结果")

    def assert_processing_lease(self, job_id: str) -> None:
        """若上下文携带领取凭证，则核对任务编号和租约是否仍然有效。"""
        lease = current_job_lease.get()
        if lease is None:
            return
        if lease.job_id != job_id:
            raise JobLeaseLostError("当前任务与领取凭证不匹配")
        with self._connect() as conn:
            lease.assert_processing(conn)

    def renew_processing_lease(self, job_id: str, owner: str, lease_seconds: int) -> bool:
        """按秒延长当前领取人的处理期限，返回数据库是否成功续租。"""
        # 草稿审批和 SMTP 投递有各自的生命周期。处理线程只续租尚未过期的 processing。
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now_value = self.clock()
            deadline = self.timestamp(now_value + timedelta(seconds=lease_seconds))
            updated = conn.execute(
                """
                UPDATE mail_jobs SET lease_expires_at=?
                WHERE id=? AND lease_owner=? AND status='processing' AND lease_expires_at>?
            """,
                (deadline, job_id, owner, self.timestamp(now_value)),
            )
            return updated.rowcount == 1

    @staticmethod
    def _check_claim(job, now, *, actor=None, allow_prepared=False):
        """在写锁内核对本次领取。SMTP 连接明确失败时仍可由原进程安排重试。"""
        lease = current_job_lease.get()
        if lease is not None:
            valid_status = job["status"] == JobStatus.PROCESSING.value or (
                allow_prepared and job["status"] == JobStatus.SEND_PREPARED.value
            )
            if (
                not valid_status
                or lease.job_id != job["id"]
                or lease.owner != job["lease_owner"]
                or not job["lease_expires_at"]
            ):
                raise JobLeaseLostError("本次领取已失效，不能修改当前任务")
        elif (
            actor is not None
            and job["lease_owner"]
            and actor != job["lease_owner"]
            and (actor or job["status"] == JobStatus.PROCESSING.value)
        ):
            raise JobLeaseLostError("任务已由其他进程领取")
        if job["lease_expires_at"] and job["lease_expires_at"] <= now:
            raise JobLeaseLostError("任务租约已到期")

    def redraft_version(self, message_id: str) -> str:
        """读取人工工单、原文和队列的联合版本，无权重新起草时返回空串。"""
        with self._connect() as conn:
            conn.execute("BEGIN")
            return self._redraft_snapshot(conn, message_id)[0]

    def _redraft_snapshot(self, conn, message_id: str) -> tuple[str, str]:
        """拒绝已结案、过滤中、跨邮箱或已登记投递的来信，返回版本及关联任务编号。"""
        register_mail_scope(conn)
        row = conn.execute(
            """SELECT p.sender,p.subject,p.original_body,p.in_reply_to,p.intent,p.first_processed_at,
                      p.attachment_manifest,p.media_manifest,p.multimodal_trace,p.decision_trace,
                      COALESCE(t.version,0),COALESCE(t.status,'unassigned')
               FROM processed_emails p LEFT JOIN manual_tickets t ON t.message_id=p.message_id
               WHERE p.message_id=? AND p.status='escalated'
                 AND COALESCE(t.status,'')<>'resolved'
                 AND NOT mail_excluded(p.sender,p.subject,p.original_body,p.message_id)
                 AND NOT EXISTS (SELECT 1 FROM outbound_deliveries d
                     WHERE d.business_message_id=p.message_id
                       AND d.status IN ('prepared','sending','uncertain','accepted'))""",
            (message_id,),
        ).fetchone()
        if not row:
            return "", ""
        # 多次发现的原件可能共用编号，不允许和仍在处理的任务同时起草。
        jobs = conn.execute(
            """SELECT id,account,status,raw_sha256,raw_path FROM mail_jobs
               WHERE message_id=? ORDER BY created_at DESC,id DESC""",
            (message_id,),
        ).fetchall()
        if any(
            (self.account and job["account"] != self.account)
            or job["status"] not in ("escalated", "duplicate", "skipped_stale")
            for job in jobs
        ):
            return "", ""
        job_id = next((j["id"] for j in jobs if j["status"] == "escalated"), "")
        if jobs and not job_id:
            return "", ""
        # 旧版邮件可以没有队列记录，后续批准时由 ensure_review_job 补建。
        payload = [message_id, list(row), [list(job) for job in jobs]]
        version = hashlib.sha256(json.dumps(payload, default=str).encode("utf-8")).hexdigest()
        return version, job_id

    def save_operator_draft(
        self,
        message_id: str,
        version: str,
        *,
        body: str,
        path: str,
        actor: str,
        category: str,
        detected: str,
        trace: dict,
        hit_count: int,
    ) -> None:
        """原子提交人工起草的分类、依据、审核正文及操作记录，不创建任何投递。"""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current, job_id = self._redraft_snapshot(conn, message_id)
            if not current or current != version:
                raise ValueError("工单、原件或投递状态已变化，请刷新后重新核对")
            now = self._now()
            row = conn.execute(
                "SELECT intent,decision_trace FROM processed_emails WHERE message_id=?",
                (message_id,),
            ).fetchone()
            # 保留收件初判，避免手动纠错改变灰度样本的初始分流数据。
            decision = self.db.parse_decision_trace(row)
            decision["manual_draft"] = {
                "actor": actor,  # 发起本次重新起草的登录用户
                "created_at": now,  # 待审核草稿保存时间
                "original_intent": row["intent"],  # 原始邮件的分流类别
                "detected_intent": detected,  # 本次模型重新识别的类别
                "intent": category,  # 人工更正或接受模型判断后的最终类别
                "local_knowledge_hits": hit_count,  # 达到阈值的本地检索片段数
            }
            conn.execute(
                """UPDATE processed_emails SET status='draft_ready',intent=?,draft_text=?,
                   draft_path=?,retrieval_trace=?,decision_trace=? WHERE message_id=?""",
                (
                    category,
                    body,
                    path,
                    json.dumps(trace, ensure_ascii=False),
                    json.dumps(decision, ensure_ascii=False),
                    message_id,
                ),
            )
            if job_id:
                require_transition("escalated", "draft_ready", JOB_TRANSITIONS)
                conn.execute(
                    "UPDATE mail_jobs SET status='draft_ready',updated_at=?,finished_at=? WHERE id=?",
                    (now, now, job_id),
                )
                self._append_event(
                    conn,
                    job_id,
                    "operator_draft",
                    "escalated",
                    "draft_ready",
                    actor,
                    "人工重新起草，等待审核",
                    metadata=decision["manual_draft"],
                )

    def restore_filtered_job(
        self, conn: sqlite3.Connection, job_id: str, email: ParsedEmail, actor: str
    ) -> None:
        """在过滤箱的写事务内恢复已校验原件，保留邮箱标记并禁止自动投递。"""
        job = conn.execute("SELECT * FROM mail_jobs WHERE id=?", (job_id,)).fetchone()
        if (
            not job
            or job["status"] != JobStatus.SKIPPED_PROMOTION.value
            or job["account"] != self.account
            or job["folder"] != "INBOX"
            or not job["raw_path"]
            or job["message_id"] != email.message_id
        ):
            raise ValueError("原件或任务状态已更改，请刷新过滤箱")
        if conn.execute(
            """SELECT 1 FROM processed_emails WHERE message_id=?
               UNION ALL SELECT 1 FROM outbound_deliveries WHERE business_message_id=?
               UNION ALL SELECT 1 FROM mail_jobs WHERE message_id=? AND id<>?
                   AND status NOT IN ('skipped_promotion','duplicate','skipped_stale')""",
            (email.message_id, email.message_id, email.message_id, job_id),
        ).fetchone():
            raise ValueError("已存在同编号的邮件或投递记录，请在原邮箱核对")
        now = self._now()  # 以恢复时间作为人工跟进起点，保留原始收到时间。
        require_transition(job["status"], JobStatus.ESCALATED.value, JOB_TRANSITIONS)
        conn.execute(
            """INSERT INTO processed_emails
                (message_id,subject,sender,received_at,first_processed_at,status,original_body,
                 in_reply_to,notes,decision_trace)
               VALUES (?,?,?,?,?,'escalated',?,?,?,?)""",
            (
                email.message_id,
                email.subject,
                email.sender,
                email.received_at or now,
                now,
                email.body_text,
                email.in_reply_to,
                "从过滤箱恢复，请人工核实原件及附件",
                json.dumps({"action": "escalated", "blocking_reasons": ["filter_restored"]}),
            ),
        )
        conn.execute(
            """UPDATE mail_jobs SET status='escalated', seen_hold=1, finished_at=?, updated_at=?
               WHERE id=?""",
            (now, now, job_id),
        )
        self._append_event(
            conn, job_id, "filter_restored", job["status"], "escalated", actor, "从过滤箱恢复"
        )

    def complete_job(
        self,
        job_id: str,
        target,
        actor: str = "",
        *,
        filtered_message: ParsedEmail | None = None,
        filter_code: str = "",
    ):
        """校验领取权后结束任务，已回复的重复件按重复任务记账。

        filtered_message 仅用于提取过滤件信头，filter_code 记录本次命中的规则类型。
        """
        target_value = target.value if isinstance(target, JobStatus) else str(target)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = self._now()
            row = conn.execute("SELECT * FROM mail_jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                raise KeyError(job_id)
            self._check_claim(row, now, actor=actor)
            # 正常 SMTP 成功已在投递事务内结束任务。处理器返回 SENT 而任务仍
            # 在 processing 时，仅允许引用已经办结的原件，不为重复件伪造发信。
            if target_value in (JobStatus.SENT.value, JobStatus.DUPLICATE.value):
                if not conn.execute(
                    "SELECT 1 FROM processed_emails WHERE message_id=? AND status='replied'",
                    (row["message_id"],),
                ).fetchone():
                    raise ValueError("非法状态转换，缺少已回复的原件，不能跳过投递")
                target_value = JobStatus.DUPLICATE.value
            require_transition(row["status"], target_value, JOB_TRANSITIONS)
            # 过滤摘要和任务终态一起提交，任一步失败均可安全重试。
            if filtered_message is not None and target_value == JobStatus.SKIPPED_PROMOTION.value:
                record_filtered(conn, job_id, filtered_message, filter_code)
            # 这里记录自动处理结束的时间。生成草稿后仍可通过人工审核进入投递流程。
            finished_at = now if JobStatus(target_value) in TERMINAL_JOB_STATUSES else None
            conn.execute(
                """
                UPDATE mail_jobs SET status=?, lease_owner=NULL, lease_expires_at=NULL,
                    next_attempt_at=NULL, updated_at=?, finished_at=? WHERE id=?
            """,
                (target_value, now, finished_at, job_id),
            )
            self._append_event(
                conn,
                job_id,
                "duplicate_skipped" if target_value == JobStatus.DUPLICATE.value else "completed",
                row["status"],
                target_value,
                actor,
            )
            return conn.execute("SELECT * FROM mail_jobs WHERE id=?", (job_id,)).fetchone()

    def fail_job(self, job_id: str, error: str, max_attempts: int, retry_delays, actor: str = ""):
        """按尝试次数和秒级间隔安排重试或转死信，未决投递留给恢复流程。"""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now_value = self.clock()
            now = self.timestamp(now_value)
            row = conn.execute("SELECT * FROM mail_jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                raise KeyError(job_id)
            self._check_claim(row, now, actor=actor, allow_prepared=True)
            if row["status"] == JobStatus.SEND_PREPARED.value:
                # 只有明确未提交给 SMTP 的投递才可继续普通重试。
                # 已准备但尚未获知结果的记录保留独立租期，交给投递恢复流程。
                delivery = conn.execute(
                    """
                    SELECT status, started_at FROM outbound_deliveries
                    WHERE job_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1
                """,
                    (job_id,),
                ).fetchone()
                if (
                    not delivery
                    or delivery["status"] != DeliveryStatus.FAILED_SAFE.value
                    or delivery["started_at"] is not None
                ):
                    return JobStatus.SEND_PREPARED
            attempts = int(row["attempt_count"])
            target = JobStatus.DEAD_LETTER if attempts >= max_attempts else JobStatus.RETRY_WAIT
            require_transition(row["status"], target.value, JOB_TRANSITIONS)
            next_attempt = None
            if target == JobStatus.RETRY_WAIT:
                # 领取任务时已累计本次尝试。超过间隔表长度后，后续重试沿用最后一个间隔。
                index = min(max(attempts - 1, 0), len(retry_delays) - 1)
                next_attempt = self.timestamp(
                    now_value + timedelta(seconds=int(retry_delays[index]))
                )
            conn.execute(
                """
                UPDATE mail_jobs SET status=?, next_attempt_at=?, lease_owner=NULL,
                    lease_expires_at=NULL, last_error=?, updated_at=?, finished_at=?
                WHERE id=?
            """,
                (
                    target.value,
                    next_attempt,
                    str(error)[:1000],
                    now,
                    now if target == JobStatus.DEAD_LETTER else None,
                    job_id,
                ),
            )
            self._append_event(
                conn,
                job_id,
                "dead_lettered" if target == JobStatus.DEAD_LETTER else "retry_scheduled",
                row["status"],
                target.value,
                actor,
                str(error)[:1000],
                metadata={"attempt_count": attempts, "next_attempt_at": next_attempt},
            )
        return target

    def _preparation_window(self) -> tuple[str, str]:
        """返回本次投递准备的登记时间和到期时间。"""
        # 准备阶段单独计时，避免收件任务即将到期时误回收正在登录 SMTP 的投递。
        started = self.clock()
        return self.timestamp(started), self.timestamp(started + self.prepared_lease)

    def create_delivery(
        self,
        *,
        job_id,
        business_message_id,
        email_message_id,
        recipient,
        subject,
        body,
        body_sha256,
        created_by,
        in_reply_to="",
        supersedes_id=None,
        review_version=None,
    ):
        """校验重复投递及可选的审核版本，冻结收件人和正文，登记待发送记录。"""
        delivery_id = uuid.uuid4().hex
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now, deadline = self._preparation_window()
            if current_job_lease.get() is not None and not job_id:
                raise JobLeaseLostError("队列任务的投递必须关联原任务")
            # 按客户原邮件去重，即使不同任务生成了不同的回复 ID，也要先检查历史投递。
            blocking = conn.execute(
                """
                SELECT * FROM outbound_deliveries
                WHERE business_message_id=?
                  AND status IN ('prepared','sending','uncertain','accepted')
                ORDER BY created_at DESC LIMIT 1
            """,
                (business_message_id,),
            ).fetchone()
            if blocking:
                if blocking["status"] == DeliveryStatus.ACCEPTED.value:
                    raise ValueError("该邮件已经发送，不能创建第二次投递")
                if blocking["status"] == DeliveryStatus.UNCERTAIN.value:
                    raise ValueError("该邮件存在待确认投递，必须先人工确认")
                raise ValueError("该邮件已经存在活动投递记录")
            if review_version is not None:
                # 复核通过与冻结收件人、正文必须共用同一把写锁，直到 prepared 提交。
                review = self._require_review(conn, business_message_id, review_version)
                if review["sender"] != recipient or review["subject"] != subject:
                    raise ValueError("收件人或邮件主题已改变，请刷新后重新审核")
                if review["draft_text"] != body:
                    raise ValueError("待投递正文与确认的草稿不一致，请刷新后重新审核")
            if job_id:
                job = conn.execute("SELECT * FROM mail_jobs WHERE id=?", (job_id,)).fetchone()
                if not job:
                    raise KeyError(job_id)
                self._check_claim(job, now)
                existing = conn.execute(
                    """
                    SELECT id FROM outbound_deliveries
                    WHERE job_id=? AND status IN ('prepared','sending','uncertain','accepted')
                    LIMIT 1
                """,
                    (job_id,),
                ).fetchone()
                if existing and not supersedes_id:
                    raise ValueError("该任务已经存在投递记录")
                require_transition(job["status"], JobStatus.SEND_PREPARED.value, JOB_TRANSITIONS)
                conn.execute(
                    """
                    UPDATE mail_jobs SET status=?, lease_expires_at=?, updated_at=?,
                        finished_at=NULL WHERE id=?
                """,
                    (JobStatus.SEND_PREPARED.value, deadline, now, job_id),
                )
            try:
                conn.execute(
                    """
                    INSERT INTO outbound_deliveries
                        (id, job_id, business_message_id, email_message_id, recipient,
                         subject, body, in_reply_to, body_sha256, status, created_by,
                         supersedes_id, created_at, lease_expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    (
                        delivery_id,
                        job_id,
                        business_message_id,
                        email_message_id,
                        recipient,
                        subject,
                        body,
                        in_reply_to,
                        body_sha256,
                        DeliveryStatus.PREPARED.value,
                        created_by,
                        supersedes_id,
                        now,
                        deadline,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("该邮件已经存在活动投递记录") from exc
            self._append_event(
                conn,
                job_id,
                "delivery_prepared",
                job["status"] if job_id else "",
                JobStatus.SEND_PREPARED.value if job_id else "",
                created_by,
                delivery_id=delivery_id,
            )
        return delivery_id

    def mark_delivery_sending(
        self, delivery_id: str, lease_seconds: int, *, automatic: bool = False
    ) -> bool:
        """原子确认发送资格。返回 False 表示工作台已将自动投递转回人工审核。"""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # 等待写锁期间也可能超时，拿到锁后再确定本次提交时间。
            now_value = self.clock()
            now = self.timestamp(now_value)
            delivery = conn.execute(
                "SELECT * FROM outbound_deliveries WHERE id=?", (delivery_id,)
            ).fetchone()
            if not delivery:
                raise KeyError(delivery_id)
            if delivery["status"] == DeliveryStatus.CANCELLED.value:
                raise DeliveryCancelledError("投递已撤销，请刷新后核对邮件")
            require_transition(
                delivery["status"], DeliveryStatus.SENDING.value, DELIVERY_TRANSITIONS
            )
            deadline = delivery["lease_expires_at"]
            expired = (
                deadline <= now
                if deadline is not None
                else delivery["created_at"] <= self.timestamp(now_value - self.prepared_lease)
            )
            if expired:
                self._cancel_expired_preparation(conn, delivery, now)
            elif automatic and self._auto_send_disabled(conn):
                self._cancel_prepared_as_draft(
                    conn,
                    delivery,
                    now,
                    reason="工作台已停止自动发送，回复保留为待审核草稿",
                    event_type="auto_delivery_paused",
                )
                return False
            else:
                lease = self.timestamp(now_value + timedelta(seconds=lease_seconds))
                self._start_delivery(conn, delivery, now, lease)
                return True
        # 先提交撤销及草稿，再通知调用方中止。事务内抛出异常会把恢复结果一同回滚。
        raise DeliveryCancelledError("投递准备已超时，请刷新后重新审核")

    @staticmethod
    def _auto_send_disabled(conn):
        """判断工作台是否已明确切换到非全自动模式。"""
        # 与工作台写入设置共用同一把写锁。尚无设置时沿用应用已校验的配置文件默认值。
        setting = conn.execute(
            "SELECT value FROM app_settings WHERE key='workflow_mode'"
        ).fetchone()
        return setting is not None and setting["value"] != "full_auto"

    def _start_delivery(self, conn, delivery, now, lease):
        """发送一旦登记为 sending，远端就可能收到邮件，后续模式切换不能撤销这笔投递。"""
        delivery_id = delivery["id"]
        conn.execute(
            """
            UPDATE outbound_deliveries SET status=?, started_at=?,
                lease_expires_at=? WHERE id=?
        """,
            (DeliveryStatus.SENDING.value, now, lease, delivery_id),
        )
        if delivery["job_id"]:
            job = conn.execute(
                "SELECT * FROM mail_jobs WHERE id=?", (delivery["job_id"],)
            ).fetchone()
            require_transition(job["status"], JobStatus.SENDING.value, JOB_TRANSITIONS)
            conn.execute(
                """
                UPDATE mail_jobs SET status=?, lease_expires_at=?, updated_at=?
                WHERE id=?
            """,
                (JobStatus.SENDING.value, lease, now, job["id"]),
            )
        self._append_event(
            conn,
            delivery["job_id"],
            "delivery_started",
            DeliveryStatus.PREPARED.value,
            DeliveryStatus.SENDING.value,
            delivery_id=delivery_id,
        )

    def accept_delivery(
        self, delivery_id: str, smtp_response: str = "", actor: str = "", reason: str = ""
    ):
        """确认服务器已接受回复，同时更新任务、邮件和客户会话记录。"""
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            delivery = conn.execute(
                "SELECT * FROM outbound_deliveries WHERE id=?", (delivery_id,)
            ).fetchone()
            if not delivery:
                raise KeyError(delivery_id)
            require_transition(
                delivery["status"], DeliveryStatus.ACCEPTED.value, DELIVERY_TRANSITIONS
            )
            conn.execute(
                """
                UPDATE outbound_deliveries SET status=?, smtp_response=?,
                    lease_expires_at=NULL, completed_at=? WHERE id=?
            """,
                (
                    DeliveryStatus.ACCEPTED.value,
                    str(smtp_response)[:1000],
                    now,
                    delivery_id,
                ),
            )
            if delivery["job_id"]:
                job = conn.execute(
                    "SELECT * FROM mail_jobs WHERE id=?", (delivery["job_id"],)
                ).fetchone()
                require_transition(job["status"], JobStatus.SENT.value, JOB_TRANSITIONS)
                conn.execute(
                    """
                    UPDATE mail_jobs SET status=?, lease_owner=NULL,
                        lease_expires_at=NULL, updated_at=?, finished_at=? WHERE id=?
                """,
                    (JobStatus.SENT.value, now, now, job["id"]),
                )
            conn.execute(
                """
                UPDATE processed_emails SET status='replied', draft_text=?,
                    replied_at=?, last_error='' WHERE message_id=?
            """,
                (delivery["body"], now, delivery["business_message_id"]),
            )
            mail = conn.execute(
                "SELECT sender FROM processed_emails WHERE message_id=?",
                (delivery["business_message_id"],),
            ).fetchone()
            if mail:
                # 草稿阶段可能已记录回复，确认发送时只补记尚未保存的正文。
                already = conn.execute(
                    """
                    SELECT 1 FROM conversation_history
                    WHERE message_id=? AND role='agent' AND content=? LIMIT 1
                """,
                    (delivery["business_message_id"], delivery["body"]),
                ).fetchone()
                if not already:
                    conn.execute(
                        """
                        INSERT INTO conversation_history
                            (sender_email, message_id, role, content, created_at)
                        VALUES (?, ?, 'agent', ?, ?)
                    """,
                        (
                            mail["sender"],
                            delivery["business_message_id"],
                            delivery["body"],
                            now,
                        ),
                    )
            self._append_event(
                conn,
                delivery["job_id"],
                "delivery_accepted",
                delivery["status"],
                DeliveryStatus.ACCEPTED.value,
                actor=actor,
                reason=reason,
                delivery_id=delivery_id,
            )

    def fail_delivery_safely(self, delivery_id: str, detail: str = ""):
        """记录明确未提交的投递及失败原因，若已撤销则拒绝覆盖。"""
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            delivery = conn.execute(
                "SELECT * FROM outbound_deliveries WHERE id=?", (delivery_id,)
            ).fetchone()
            if not delivery:
                raise KeyError(delivery_id)
            # 等待 SMTP 登录时，另一进程可能已把超时投递恢复为草稿。
            if delivery["status"] == DeliveryStatus.CANCELLED.value:
                raise DeliveryCancelledError("投递状态已撤销，请刷新后核对邮件")
            require_transition(
                delivery["status"], DeliveryStatus.FAILED_SAFE.value, DELIVERY_TRANSITIONS
            )
            conn.execute(
                """
                UPDATE outbound_deliveries SET status=?, smtp_response=?,
                    lease_expires_at=NULL, completed_at=? WHERE id=?
            """,
                (
                    DeliveryStatus.FAILED_SAFE.value,
                    str(detail)[:1000],
                    now,
                    delivery_id,
                ),
            )
            self._append_event(
                conn,
                delivery["job_id"],
                "delivery_failed_safe",
                delivery["status"],
                DeliveryStatus.FAILED_SAFE.value,
                reason=detail,
                delivery_id=delivery_id,
            )

    def mark_delivery_uncertain(self, delivery_id: str, detail: str = ""):
        """保留无法确认的投递及其原因，并将关联任务交由人工核实。"""
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            delivery = conn.execute(
                "SELECT * FROM outbound_deliveries WHERE id=?", (delivery_id,)
            ).fetchone()
            if not delivery:
                raise KeyError(delivery_id)
            require_transition(
                delivery["status"], DeliveryStatus.UNCERTAIN.value, DELIVERY_TRANSITIONS
            )
            conn.execute(
                """
                UPDATE outbound_deliveries SET status=?, smtp_response=?,
                    lease_expires_at=NULL, completed_at=? WHERE id=?
            """,
                (
                    DeliveryStatus.UNCERTAIN.value,
                    str(detail)[:1000],
                    now,
                    delivery_id,
                ),
            )
            if delivery["job_id"]:
                job = conn.execute(
                    "SELECT * FROM mail_jobs WHERE id=?", (delivery["job_id"],)
                ).fetchone()
                require_transition(
                    job["status"], JobStatus.AWAITING_CONFIRMATION.value, JOB_TRANSITIONS
                )
                conn.execute(
                    """
                    UPDATE mail_jobs SET status=?, lease_owner=NULL,
                        lease_expires_at=NULL, updated_at=? WHERE id=?
                """,
                    (JobStatus.AWAITING_CONFIRMATION.value, now, job["id"]),
                )
            self._append_event(
                conn,
                delivery["job_id"],
                "delivery_uncertain",
                delivery["status"],
                DeliveryStatus.UNCERTAIN.value,
                reason=detail,
                delivery_id=delivery_id,
            )

    def cancel_uncertain_delivery(self, delivery_id: str, actor: str, reason: str):
        """记录人工授权重发，撤销待确认记录并返回原投递快照。"""
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            delivery = conn.execute(
                "SELECT * FROM outbound_deliveries WHERE id=?", (delivery_id,)
            ).fetchone()
            if not delivery:
                raise KeyError(delivery_id)
            require_transition(
                delivery["status"], DeliveryStatus.CANCELLED.value, DELIVERY_TRANSITIONS
            )
            conn.execute(
                """
                UPDATE outbound_deliveries SET status=?, completed_at=? WHERE id=?
            """,
                (DeliveryStatus.CANCELLED.value, now, delivery_id),
            )
            self._append_event(
                conn,
                delivery["job_id"],
                "delivery_resend_authorized",
                delivery["status"],
                DeliveryStatus.CANCELLED.value,
                actor,
                reason,
                delivery_id,
            )
        return delivery

    def replace_uncertain_delivery(
        self, delivery_id: str, *, email_message_id: str, actor: str, reason: str
    ):
        """在同一事务中撤销待确认投递并准备替代回复，避免中途留下可重复发送的空档。"""
        replacement_id = uuid.uuid4().hex
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now, deadline = self._preparation_window()
            original = conn.execute(
                "SELECT * FROM outbound_deliveries WHERE id=?", (delivery_id,)
            ).fetchone()
            if not original:
                raise KeyError(delivery_id)
            require_transition(
                original["status"],
                DeliveryStatus.CANCELLED.value,
                DELIVERY_TRANSITIONS,
            )
            accepted = conn.execute(
                """
                SELECT id FROM outbound_deliveries
                WHERE business_message_id=? AND status='accepted' LIMIT 1
            """,
                (original["business_message_id"],),
            ).fetchone()
            if accepted:
                raise ValueError("该邮件已经发送，不能创建第二次投递")

            # 先撤销旧投递以释放唯一索引，随后写入替代记录。任何一步失败都会一起回滚。
            conn.execute(
                """
                UPDATE outbound_deliveries SET status=?, completed_at=? WHERE id=?
            """,
                (DeliveryStatus.CANCELLED.value, now, delivery_id),
            )

            if original["job_id"]:
                job = conn.execute(
                    "SELECT * FROM mail_jobs WHERE id=?", (original["job_id"],)
                ).fetchone()
                require_transition(job["status"], JobStatus.SEND_PREPARED.value, JOB_TRANSITIONS)
                conn.execute(
                    """
                    UPDATE mail_jobs SET status=?, lease_owner=NULL,
                        lease_expires_at=?, updated_at=?, finished_at=NULL
                    WHERE id=?
                """,
                    (JobStatus.SEND_PREPARED.value, deadline, now, job["id"]),
                )

            conn.execute(
                """
                INSERT INTO outbound_deliveries
                    (id, job_id, business_message_id, email_message_id, recipient,
                     subject, body, in_reply_to, body_sha256, status, created_by,
                     supersedes_id, created_at, lease_expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    replacement_id,
                    original["job_id"],
                    original["business_message_id"],
                    email_message_id,
                    original["recipient"],
                    original["subject"],
                    original["body"],
                    original["in_reply_to"],
                    original["body_sha256"],
                    DeliveryStatus.PREPARED.value,
                    actor,
                    delivery_id,
                    now,
                    deadline,
                ),
            )
            self._append_event(
                conn,
                original["job_id"],
                "delivery_resend_authorized",
                original["status"],
                DeliveryStatus.CANCELLED.value,
                actor,
                reason,
                delivery_id,
            )
            self._append_event(
                conn,
                original["job_id"],
                "delivery_prepared",
                JobStatus.AWAITING_CONFIRMATION.value if original["job_id"] else "",
                JobStatus.SEND_PREPARED.value if original["job_id"] else "",
                actor,
                reason,
                replacement_id,
                metadata={"supersedes_id": delivery_id},
            )
        return replacement_id

    def dead_letter_authorized_resend(self, job_id: str, actor: str, reason: str):
        """将授权重发时明确未提交的任务转为死信，保留原因供人工处置。"""
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM mail_jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                raise KeyError(job_id)
            require_transition(row["status"], JobStatus.DEAD_LETTER.value, JOB_TRANSITIONS)
            conn.execute(
                """
                UPDATE mail_jobs SET status=?, lease_owner=NULL, lease_expires_at=NULL,
                    next_attempt_at=NULL, last_error=?, updated_at=?, finished_at=?
                WHERE id=?
            """,
                (
                    JobStatus.DEAD_LETTER.value,
                    str(reason)[:1000],
                    now,
                    now,
                    job_id,
                ),
            )
            self._append_event(
                conn,
                job_id,
                "authorized_resend_failed_safe",
                row["status"],
                JobStatus.DEAD_LETTER.value,
                actor,
                reason,
            )

    def _cancel_prepared_as_draft(self, conn, delivery, now, *, reason, event_type):
        """调用方持有写锁。撤销投递、恢复草稿和记录操作必须一起提交。"""
        cancelled = conn.execute(
            """
            UPDATE outbound_deliveries SET status='cancelled', lease_expires_at=NULL,
                completed_at=?, smtp_response=? WHERE id=? AND status='prepared'
        """,
            (now, reason, delivery["id"]),
        )
        if cancelled.rowcount != 1:
            raise ValueError("投递已离开准备阶段，不能撤销")

        target, error = self._restore_prepared_for_review(conn, delivery, now, reason)
        self._append_event(
            conn,
            delivery["job_id"],
            event_type,
            DeliveryStatus.PREPARED.value,
            DeliveryStatus.CANCELLED.value,
            reason=error or reason,
            delivery_id=delivery["id"],
            metadata={"job_status": target.value} if delivery["job_id"] else None,
        )

    @staticmethod
    def _restore_prepared_for_review(conn, delivery, now, reason):
        """将可恢复的邮件退回待审，若业务记录已删除或办结则将关联任务转死信。"""
        # 原始邮件可能已按保留期清理。人工草稿保留现有路径和最新编辑内容，
        # 自动生成的回复则直接从投递快照恢复，重新审批前不再尝试发送。
        restored = conn.execute(
            """
            UPDATE processed_emails SET status='draft_ready',
                draft_text=CASE WHEN status='draft_ready' AND COALESCE(draft_text, '')!=''
                    THEN draft_text ELSE ? END,
                draft_path=CASE WHEN status='draft_ready' THEN draft_path ELSE '' END,
                notes=?
            WHERE message_id=? AND status IN ('pending','draft_ready','failed','retry')
        """,
            (delivery["body"], reason, delivery["business_message_id"]),
        )
        target = JobStatus.DRAFT_READY if restored.rowcount else JobStatus.DEAD_LETTER
        # 业务邮件已删除或已办结时，保留异常任务供人工核对，不重建邮件。
        error = "" if restored.rowcount else "邮件不存在或已办结，无法恢复草稿"
        if delivery["job_id"]:
            conn.execute(
                """
                UPDATE mail_jobs SET status=?, lease_owner=NULL, lease_expires_at=NULL,
                    next_attempt_at=NULL, last_error=?, updated_at=?, finished_at=?
                WHERE id=? AND status='send_prepared'
            """,
                (target.value, error, now, now, delivery["job_id"]),
            )
        return target, error

    def _cancel_expired_preparation(self, conn, delivery, now):
        """撤销准备超时且尚未提交的投递，记录重新审核原因。"""
        self._cancel_prepared_as_draft(
            conn,
            delivery,
            now,
            reason="投递准备超时，邮件尚未提交给 SMTP，请重新审核",
            event_type="prepared_expired",
        )

    def _recover_interrupted_safe_failures(self, conn, now, cutoff):
        """处理提交前已失败但仍停留在发送准备阶段的任务，返回已处理的任务编号。"""
        # 登录失败已入账，但进程可能来不及登记重试或恢复草稿。给调用方留出
        # 从失败时刻起的完整处理窗口，避免旧任务租约恰好过期时抢先恢复。
        failures = conn.execute(
            """
            SELECT d.* FROM mail_jobs j
            JOIN outbound_deliveries d ON d.job_id=j.id AND d.business_message_id=j.message_id
            WHERE j.status='send_prepared'
              AND (j.lease_expires_at IS NULL OR j.lease_expires_at<=?)
              AND d.status='failed_safe' AND d.started_at IS NULL
              AND COALESCE(d.completed_at, d.created_at)<=?
              AND NOT EXISTS (
                  SELECT 1 FROM outbound_deliveries other
                  WHERE other.business_message_id=d.business_message_id
                    AND (other.status IN ('prepared','sending','uncertain','accepted')
                         OR (other.created_at, other.rowid) > (d.created_at, d.rowid))
              )
        """,
            (now, cutoff),
        ).fetchall()
        reason = "SMTP 提交前连接或登录失败，任务处理已中断，请重新审核"
        for delivery in failures:
            # 保留原始失败状态和 SMTP 错误，仅恢复业务记录并追加任务事件。
            target, error = self._restore_prepared_for_review(conn, delivery, now, reason)
            self._append_event(
                conn,
                delivery["job_id"],
                "failed_safe_recovered",
                JobStatus.SEND_PREPARED.value,
                target.value,
                reason=error or reason,
                delivery_id=delivery["id"],
            )
        return [delivery["job_id"] for delivery in failures]

    def recover_expired(self):
        """回收超时任务，按中断阶段分别安排重试、恢复审核或等待人工核实。"""
        now_value = self.clock()
        now = self.timestamp(now_value)
        retry_at = self.timestamp(now_value + timedelta(seconds=60))
        cutoff = self.timestamp(now_value - self.prepared_lease)
        recovered = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # 旧版转交可能错误结束了任务。仅恢复有未决账本凭据的那一条，不重发。
            interrupted = conn.execute("""
                SELECT j.id, d.id AS delivery_id FROM mail_jobs j
                JOIN outbound_deliveries d ON d.job_id=j.id AND d.business_message_id=j.message_id
                WHERE j.status='escalated' AND d.status='uncertain'
            """).fetchall()
            for row in interrupted:
                conn.execute(
                    "UPDATE mail_jobs SET status='awaiting_confirmation',finished_at=NULL,updated_at=? WHERE id=?",
                    (now, row["id"]),
                )
                self._append_event(
                    conn,
                    row["id"],
                    "confirmation_restored",
                    "escalated",
                    "awaiting_confirmation",
                    reason="转交后仍需人工核实发送结果",
                    delivery_id=row["delivery_id"],
                )
                recovered.append(row["id"])
            # 旧投递没有独立租期，任务上的时间可能来自收件阶段，按投递创建时间兜底。
            # 以投递表为入口，同时覆盖没有队列任务的旧版同步回复。
            prepared = conn.execute(
                """
                SELECT * FROM outbound_deliveries
                WHERE status='prepared' AND (
                    lease_expires_at<=? OR (lease_expires_at IS NULL AND created_at<=?)
                )
                ORDER BY created_at
            """,
                (now, cutoff),
            ).fetchall()
            for delivery in prepared:
                self._cancel_expired_preparation(conn, delivery, now)
                if delivery["job_id"]:
                    recovered.append(delivery["job_id"])

            recovered.extend(self._recover_interrupted_safe_failures(conn, now, cutoff))
            rows = conn.execute(
                """
                SELECT * FROM mail_jobs
                WHERE status IN ('processing','sending')
                  AND lease_expires_at IS NOT NULL AND lease_expires_at<=?
                ORDER BY created_at
            """,
                (now,),
            ).fetchall()
            for row in rows:
                if row["status"] == JobStatus.PROCESSING.value:
                    target = JobStatus.RETRY_WAIT.value
                    conn.execute(
                        """
                        UPDATE mail_jobs SET status=?, next_attempt_at=?,
                            lease_owner=NULL, lease_expires_at=NULL, updated_at=?
                        WHERE id=?
                    """,
                        (target, retry_at, now, row["id"]),
                    )
                    event = "lease_recovered"
                else:
                    # 发送租约到期时，服务器可能已接收邮件。等待人工核实可避免重复投递。
                    target = JobStatus.AWAITING_CONFIRMATION.value
                    conn.execute(
                        """
                        UPDATE mail_jobs SET status=?, lease_owner=NULL,
                            lease_expires_at=NULL, updated_at=? WHERE id=?
                    """,
                        (target, now, row["id"]),
                    )
                    deliveries = conn.execute(
                        """
                        SELECT id FROM outbound_deliveries
                        WHERE job_id=? AND status='sending'
                    """,
                        (row["id"],),
                    ).fetchall()
                    for delivery in deliveries:
                        conn.execute(
                            """
                            UPDATE outbound_deliveries SET status=?, lease_expires_at=NULL,
                                completed_at=?, smtp_response=? WHERE id=?
                        """,
                            (
                                DeliveryStatus.UNCERTAIN.value,
                                now,
                                "进程在发送阶段中断，结果未知",
                                delivery["id"],
                            ),
                        )
                    event = "delivery_recovery_required"
                self._append_event(
                    conn,
                    row["id"],
                    event,
                    row["status"],
                    target,
                    reason="租约过期恢复",
                )
                recovered.append(row["id"])
        return recovered
