"""SQLite 状态库：记录邮件处理、草稿审核和对话历史。"""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from ..domain.mail_jobs import JobLeaseLostError, current_job_lease


class EmailDB:
    def __init__(self, db_path: str = "./data/emails.db"):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db_path = str(Path(db_path))
        self.conn = sqlite3.connect(self.db_path, timeout=15, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=15000")
        self.conn.row_factory = sqlite3.Row
        self._init_tables()

    def _init_tables(self):
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS processed_emails (
                message_id TEXT PRIMARY KEY,
                subject TEXT,
                sender TEXT,
                received_at TEXT,
                intent TEXT,
                sentiment TEXT,
                status TEXT DEFAULT 'pending',
                draft_text TEXT,
                replied_at TEXT,
                notes TEXT,
                original_body TEXT,
                draft_path TEXT,
                in_reply_to TEXT,
                last_error TEXT,
                retry_count INTEGER DEFAULT 0,
                retrieval_trace TEXT DEFAULT '',
                media_manifest TEXT DEFAULT '',
                multimodal_trace TEXT DEFAULT '',
                decision_trace TEXT DEFAULT '',
                attachment_manifest TEXT DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS ix_processed_emails_received
                ON processed_emails(received_at);
            CREATE INDEX IF NOT EXISTS ix_processed_emails_status_received
                ON processed_emails(status, received_at);
            CREATE INDEX IF NOT EXISTS ix_processed_emails_sender_received
                ON processed_emails(lower(sender), received_at);
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT DEFAULT (datetime('now', 'localtime'))
            );
            CREATE TABLE IF NOT EXISTS conversation_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_email TEXT,
                message_id TEXT,
                role TEXT,
                content TEXT,
                created_at TEXT DEFAULT (datetime('now', 'localtime'))
            );
        """)
        # 旧库可能已有邮件和草稿。按现有表结构补齐缺列，允许应用多次启动。
        existing = {row[1] for row in self.conn.execute("PRAGMA table_info(processed_emails)")}
        migrations = {
            "original_body": "TEXT",
            "draft_path": "TEXT",
            "in_reply_to": "TEXT",
            "last_error": "TEXT",
            "retry_count": "INTEGER DEFAULT 0",
            "retrieval_trace": "TEXT DEFAULT ''",
            "media_manifest": "TEXT DEFAULT ''",
            "multimodal_trace": "TEXT DEFAULT ''",
            "decision_trace": "TEXT DEFAULT ''",
            "attachment_manifest": "TEXT DEFAULT ''",
        }
        for column, definition in migrations.items():
            if column not in existing:
                self.conn.execute(f"ALTER TABLE processed_emails ADD COLUMN {column} {definition}")
        self._repair_missing_message_ids()
        self.conn.commit()

    def _repair_missing_message_ids(self):
        """为旧数据中缺失的 Message-ID 生成稳定标识，使其可路由和删除。"""
        rows = self.conn.execute("""
            SELECT rowid, subject, sender, received_at, original_body
            FROM processed_emails
            WHERE message_id IS NULL OR message_id = ''
        """).fetchall()
        for row in rows:
            fingerprint = "\x1f".join(
                str(row[key] or "") for key in ("subject", "sender", "received_at", "original_body")
            )
            digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:32]
            message_id = f"generated-{digest}@local"
            suffix = 1
            while self.get_email(message_id):
                suffix += 1
                message_id = f"generated-{digest}-{suffix}@local"
            self.conn.execute(
                "UPDATE processed_emails SET message_id=? WHERE rowid=?",
                (message_id, row["rowid"]),
            )
        self.conn.commit()

    def is_processed(self, message_id: str) -> bool:
        row = self.conn.execute(
            "SELECT status FROM processed_emails WHERE message_id = ?", (message_id,)
        ).fetchone()
        # 失败或等待重试的邮件仍需进入处理流程，不能仅凭记录存在就跳过。
        return row is not None and row["status"] not in {"failed", "retry"}

    def _write_mail(
        self,
        sql: str,
        params: tuple,
        *,
        message_id: str = "",
        delivery_id: str = "",
        outcome: str = "",
    ):
        """处理任务必须在同一个事务中验证领取凭证并写入，避免旧结果覆盖接管方。"""
        lease = current_job_lease.get()
        if lease is None:
            # 人工审核和旧版同步入口不经过后台任务队列。
            with self.conn:
                self.conn.execute(sql, params)
            return

        # 附件提取在线程池执行。用独立连接，避免另一个线程提交尚未完成的校验事务。
        with closing(sqlite3.connect(self.db_path, timeout=15)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if delivery_id:
                # 进入投递阶段后，处理租约已经结束。只有本次投递及其任务结果都匹配时
                # 才可补写审计信息，避免迟到的回执覆盖人工确认或后续投递的结果。
                expected = {
                    "auto_sent": ("accepted", "sent"),
                    "awaiting_confirmation": ("uncertain", "awaiting_confirmation"),
                    "draft_ready": ("cancelled", "draft_ready"),
                }.get(outcome)
                if (
                    not expected
                    or not conn.execute(
                        """
                    SELECT 1 FROM outbound_deliveries d JOIN mail_jobs j ON j.id=d.job_id
                    WHERE d.id=? AND d.job_id=? AND d.business_message_id=?
                      AND d.status=? AND j.status=?
                    """,
                        (delivery_id, lease.job_id, message_id, *expected),
                    ).fetchone()
                ):
                    raise JobLeaseLostError("投递与当前任务不匹配或结果已变更，停止写入")
            else:
                lease.assert_processing(conn)
            conn.execute(sql, params)

    def mark_processed(
        self,
        message_id: str,
        subject: str,
        sender: str,
        intent: str = "",
        sentiment: str = "",
        status: str = "pending",
        original_body: str = "",
        in_reply_to: str = "",
    ):
        # 重试时更新分析结果，但保留首次入库时间，避免同一封邮件跨天重复计入工单。
        self._write_mail(
            """
            INSERT INTO processed_emails
                (message_id, subject, sender, received_at, intent, sentiment, status,
                 original_body, in_reply_to, last_error)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '')
            ON CONFLICT(message_id) DO UPDATE SET
                subject=excluded.subject, sender=excluded.sender, intent=excluded.intent,
                sentiment=excluded.sentiment, status=excluded.status,
                original_body=excluded.original_body, in_reply_to=excluded.in_reply_to,
                last_error=''
        """,
            (
                message_id,
                subject,
                sender,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                intent,
                sentiment,
                status,
                original_body,
                in_reply_to,
            ),
        )

    def update_status(
        self,
        message_id: str,
        status: str,
        draft_text: str = "",
        draft_path: str = "",
        notes: str = "",
        *,
        delivery_id: str = "",
    ):
        replied_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S") if status == "replied" else None
        # 只更新状态时，空参数表示沿用原有草稿和备注。
        self._write_mail(
            """
            UPDATE processed_emails SET status=?,
                draft_text=CASE WHEN ? != '' THEN ? ELSE draft_text END,
                draft_path=CASE WHEN ? != '' THEN ? ELSE draft_path END,
                notes=CASE WHEN ? != '' THEN ? ELSE notes END,
                replied_at=? WHERE message_id=?
        """,
            (
                status,
                draft_text,
                draft_text,
                draft_path,
                draft_path,
                notes,
                notes,
                replied_at,
                message_id,
            ),
            message_id=message_id,
            delivery_id=delivery_id,
            outcome="auto_sent" if status == "replied" else "",
        )

    def record_error(self, message_id: str, error: str, keep_status: bool = False):
        status_sql = "status=status" if keep_status else "status='failed'"
        self._write_mail(
            f"""
            UPDATE processed_emails SET {status_sql}, last_error=?,
                retry_count=COALESCE(retry_count, 0)+1 WHERE message_id=?
        """,
            (error[:1000], message_id),
        )

    def mark_failed(self, message_id: str, error: str):
        self.record_error(message_id, error)

    def get_pending_drafts(self):
        # 命令行需要列出全部待审邮件，只读取展示字段，避免同时加载正文和附件清单。
        return self.conn.execute("""
            SELECT message_id, sender, subject, draft_path
            FROM processed_emails WHERE status='draft_ready'
            ORDER BY received_at DESC, rowid DESC
        """).fetchall()

    @staticmethod
    def _email_filter(status: str, query: str) -> tuple[str, list[str]]:
        """总数与当前页共用相同的状态筛选和关键词匹配范围。"""
        clauses = []
        params = []
        if status and status != "all":
            clauses.append("status=?")
            params.append(status)
        if query.strip():
            clauses.append(
                "(subject LIKE ? OR sender LIKE ? OR intent LIKE ? OR original_body LIKE ?)"
            )
            pattern = f"%{query.strip()}%"
            params.extend([pattern] * 4)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return where, params

    def count_emails(self, status: str = "all", query: str = "") -> int:
        where, params = self._email_filter(status, query)
        return self.conn.execute(
            f"SELECT COUNT(*) FROM processed_emails{where}", params
        ).fetchone()[0]

    def get_emails(self, status: str = "all", query: str = "", limit: int = 200, offset: int = 0):
        where, params = self._email_filter(status, query)
        # 收件时间只精确到秒，同秒入库按 rowid 倒序，避免相邻页出现重复记录。
        return self.conn.execute(
            f"""
            SELECT * FROM processed_emails{where}
            ORDER BY received_at DESC, rowid DESC LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        ).fetchall()

    def get_status_counts(self):
        return {
            row["status"]: row["count"]
            for row in self.conn.execute("""
                SELECT status, COUNT(*) AS count FROM processed_emails GROUP BY status
            """).fetchall()
        }

    def get_email(self, message_id: str):
        return self.conn.execute(
            "SELECT * FROM processed_emails WHERE message_id=?", (message_id,)
        ).fetchone()

    def get_stats(self):
        return self.conn.execute("""
            SELECT status, COUNT(*) AS count FROM processed_emails GROUP BY status
            ORDER BY status
        """).fetchall()

    def get_history_for_sender(self, sender_email: str, limit: int = 5):
        return self.conn.execute(
            """
            SELECT * FROM conversation_history WHERE sender_email = ?
            ORDER BY created_at DESC LIMIT ?
        """,
            (sender_email, limit),
        ).fetchall()

    def count_customer_tickets(self, sender_email: str) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM processed_emails WHERE lower(sender) = lower(?)",
            (sender_email.strip(),),
        ).fetchone()[0]

    def get_customer_history(self, sender_email: str, limit: int = 20):
        """返回指定客户的历史工单摘要，最新工单在前。"""
        return self.conn.execute(
            """
            SELECT message_id, subject, sender, received_at, intent, sentiment, status,
                   replied_at, notes, original_body, in_reply_to, last_error, retry_count
            FROM processed_emails
            WHERE lower(sender) = lower(?)
            ORDER BY received_at DESC, rowid DESC
            LIMIT ?
        """,
            (sender_email.strip(), limit),
        ).fetchall()

    def get_today_ticket_stats(self):
        """按本地日期汇总今日接收的工单。"""
        today = datetime.now().date().isoformat()
        rows = self.conn.execute(
            """
            SELECT status, intent, COUNT(*) AS count
            FROM processed_emails
            WHERE substr(received_at, 1, 10) = ?
            GROUP BY status, intent
        """,
            (today,),
        ).fetchall()
        status_counts = {}
        intent_counts = {}
        total = 0
        for row in rows:
            count = row["count"]
            total += count
            status_counts[row["status"] or "unknown"] = (
                status_counts.get(row["status"] or "unknown", 0) + count
            )
            intent_counts[row["intent"] or "unclassified"] = (
                intent_counts.get(row["intent"] or "unclassified", 0) + count
            )
        return {
            "date": today,
            "total": total,
            "status_counts": status_counts,
            "intent_counts": intent_counts,
        }

    def get_setting(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str):
        self.conn.execute(
            """
            INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, datetime('now','localtime'))
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
        """,
            (key, value),
        )
        self.conn.commit()

    def delete_emails(self, message_ids: list[str]) -> list[str]:
        ids = list(dict.fromkeys(value for value in message_ids if value))
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        rows = self.conn.execute(
            f"SELECT message_id, draft_path FROM processed_emails WHERE message_id IN ({placeholders})",
            ids,
        ).fetchall()
        found = [row["message_id"] for row in rows]
        self.conn.execute(
            f"DELETE FROM conversation_history WHERE message_id IN ({placeholders})", ids
        )
        self.conn.execute(f"DELETE FROM processed_emails WHERE message_id IN ({placeholders})", ids)
        self.conn.commit()
        # 数据库删除已提交。草稿文件清理失败时保留本次删除结果。
        for row in rows:
            path = Path(row["draft_path"] or "")
            if path.is_file():
                try:
                    path.unlink()
                except OSError:
                    pass
        return found

    def save_retrieval_trace(self, message_id: str, trace: dict):
        self._write_mail(
            "UPDATE processed_emails SET retrieval_trace=? WHERE message_id=?",
            (json.dumps(trace, ensure_ascii=False), message_id),
        )

    def save_media_manifest(self, message_id: str, manifest: list[dict]):
        self._write_mail(
            "UPDATE processed_emails SET media_manifest=? WHERE message_id=?",
            (json.dumps(manifest, ensure_ascii=False), message_id),
        )

    def save_multimodal_trace(self, message_id: str, trace: dict):
        self._write_mail(
            "UPDATE processed_emails SET multimodal_trace=? WHERE message_id=?",
            (json.dumps(trace, ensure_ascii=False), message_id),
        )

    def save_decision_trace(self, message_id: str, trace: dict, *, delivery_id: str = ""):
        self._write_mail(
            "UPDATE processed_emails SET decision_trace=? WHERE message_id=?",
            (json.dumps(trace, ensure_ascii=False), message_id),
            message_id=message_id,
            delivery_id=delivery_id,
            outcome=trace.get("action", ""),
        )

    def save_attachment_manifest(self, message_id: str, manifest: list[dict]):
        self._write_mail(
            "UPDATE processed_emails SET attachment_manifest=? WHERE message_id=?",
            (json.dumps(manifest, ensure_ascii=False), message_id),
        )

    @staticmethod
    def parse_retrieval_trace(row) -> dict:
        try:
            return json.loads(row["retrieval_trace"] or "{}")
        except (json.JSONDecodeError, KeyError, TypeError):
            return {}

    @staticmethod
    def parse_media_manifest(row) -> list[dict]:
        try:
            value = json.loads(row["media_manifest"] or "[]")
        except (json.JSONDecodeError, KeyError, TypeError):
            return []
        return value if isinstance(value, list) else []

    @staticmethod
    def parse_multimodal_trace(row) -> dict:
        try:
            value = json.loads(row["multimodal_trace"] or "{}")
        except (json.JSONDecodeError, KeyError, TypeError):
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def parse_decision_trace(row) -> dict:
        try:
            value = json.loads(row["decision_trace"] or "{}")
        except (json.JSONDecodeError, KeyError, TypeError):
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def parse_attachment_manifest(row) -> list[dict]:
        try:
            value = json.loads(row["attachment_manifest"] or "[]")
        except (json.JSONDecodeError, KeyError, TypeError):
            return []
        return value if isinstance(value, list) else []

    def save_conversation(self, sender_email: str, message_id: str, role: str, content: str):
        self._write_mail(
            """
            INSERT INTO conversation_history (sender_email, message_id, role, content)
            VALUES (?, ?, ?, ?)
        """,
            (sender_email, message_id, role, content),
        )
