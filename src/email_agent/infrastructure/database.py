"""SQLite 状态库：记录邮件处理、草稿审核和对话历史。"""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from ..domain.mail_jobs import JobLeaseLostError, current_job_lease
from .mail_scope import init_mail_filters, register_mail_scope
from .processing_time import repair_first_processed_at


class EmailDB:
    """邮件工作台的 SQLite 存储，按 Message-ID 关联处理结果、审核草稿和客户会话。"""

    def __init__(self, db_path: str = "./data/emails.db"):
        """打开运行库并初始化表结构，写入时允许其他连接继续读取已提交的记录。"""
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        # 任务、监控等独立事务也使用此路径打开同一个数据库。
        self.db_path = str(Path(db_path))
        # 业务查询连接，按列名读取结果，遇到写锁最多等待 15 秒。
        self.conn = sqlite3.connect(self.db_path, timeout=15, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=15000")
        self.conn.row_factory = sqlite3.Row
        self._init_tables()
        init_mail_filters(self.conn)
        register_mail_scope(self.conn)

    def _init_tables(self):
        """初始化邮件、配置和会话表，并为旧记录补齐字段与可用的邮件标识。"""
        # received_at 记录收件时间，first_processed_at 记录首次处理时间，供工单跟进计时。
        # draft_text 保存正文快照，draft_path 指向可编辑的草稿文件，in_reply_to 指向上一封邮件。
        # *_trace 存放检索、识别和决策过程，*_manifest 只存文件清单，均按 JSON 读写。
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS processed_emails (
                message_id TEXT PRIMARY KEY,
                subject TEXT,
                sender TEXT,
                received_at TEXT,
                first_processed_at TEXT,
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
            # 老库有的 received_at 记录的是入库时间。启动时只补列，不推断历史值。
            "first_processed_at": "TEXT",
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

    def repair_first_processed_at(
        self, *, apply: bool = False, status: str | None = "draft_ready"
    ) -> dict[str, int]:
        """默认只读预览旧版待审邮件。修复时使用独立事务重新核对同一批证据。"""
        mode = "rw" if apply else "ro"
        uri = f"{Path(self.db_path).resolve().as_uri()}?mode={mode}"
        with closing(sqlite3.connect(uri, uri=True, timeout=15)) as conn:
            return repair_first_processed_at(conn, apply=apply, status=status)

    def is_processed(self, message_id: str) -> bool:
        """判断再次遇到同一邮件时能否跳过处理，失败和待重试记录仍需处理。"""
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

    def open_ticket(self, email):
        """首次解析成功后先建工单，重复提交不重置原处理结果。"""
        first_processed = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._write_mail(
            """
            INSERT INTO processed_emails
                (message_id, subject, sender, received_at, first_processed_at, status,
                 original_body, in_reply_to)
            VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
            ON CONFLICT(message_id) DO NOTHING
            """,
            (
                email.message_id,
                email.subject,
                email.sender,
                email.received_at or first_processed,
                first_processed,
                email.body_text,
                email.in_reply_to,
            ),
        )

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
        *,
        received_at: str = "",
    ):
        """按邮件标识写入最新分类、正文与处理状态，并清除先前的错误信息。"""
        # 首次处理时间与收件时间分别保存，重试或跨日补收都不覆盖原始时间。
        first_processed = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._write_mail(
            """
            INSERT INTO processed_emails
                (message_id, subject, sender, received_at, first_processed_at, intent, sentiment, status,
                 original_body, in_reply_to, last_error)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')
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
                received_at or first_processed,
                first_processed,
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
        """同步审核状态和草稿信息，切换至 replied 时记录本次回复时间。"""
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
        """截取前 1000 个字符记录最近错误并累加重试次数，可选择保留原状态。"""
        status_sql = "status=status" if keep_status else "status='failed'"
        self._write_mail(
            f"""
            UPDATE processed_emails SET {status_sql}, last_error=?,
                retry_count=COALESCE(retry_count, 0)+1 WHERE message_id=?
        """,
            (error[:1000], message_id),
        )

    def mark_failed(self, message_id: str, error: str):
        """将邮件标记为处理失败，使其能够再次进入处理流程。"""
        self.record_error(message_id, error)

    def _mail_overview(self, *, include_excluded: bool = False):
        """列表、统计和审核入口统一用投递状态覆盖尚未更新的业务状态。"""
        effective = "p.status"
        if self._has_delivery_ledger():
            effective = """COALESCE((
                SELECT CASE d.status WHEN 'uncertain' THEN 'awaiting_confirmation'
                         WHEN 'accepted' THEN 'replied' ELSE d.status END
                FROM outbound_deliveries d
                WHERE d.business_message_id=p.message_id
                  AND d.status IN ('prepared','sending','uncertain','accepted')
                ORDER BY d.created_at DESC, d.rowid DESC LIMIT 1
            ), p.status)"""
        # 在分页之前排除旧平台通知和广告。售后分析需要单独统计被排除的数量。
        scope = (
            ""
            if include_excluded
            else ("WHERE NOT mail_excluded(p.sender, p.subject, p.original_body, p.message_id)")
        )
        return f"""(SELECT p.*, p.rowid AS sort_id, {effective} AS visible_status
                    FROM processed_emails p {scope}) AS m"""

    def get_pending_drafts(self):
        """按收件时间倒序列出仍可审核的草稿及其文件路径。"""
        # 命令行需要列出全部待审邮件，只读取展示字段，避免同时加载正文和附件清单。
        return self.conn.execute(f"""
            SELECT message_id, sender, subject, draft_path
            FROM {self._mail_overview()} WHERE visible_status='draft_ready'
            ORDER BY received_at DESC, sort_id DESC
        """).fetchall()

    @staticmethod
    def _email_filter(status: str, query: str) -> tuple[str, list[str]]:
        """总数与当前页共用相同的状态筛选和关键词匹配范围。"""
        clauses = []
        params = []
        if status == "historical_review":
            clauses.append("""visible_status='escalated' AND EXISTS (
                SELECT 1 FROM mail_jobs j JOIN mail_job_events ev ON ev.job_id=j.id
                WHERE j.message_id=m.message_id AND ev.event_type='historical_review'
            )""")
        elif status and status != "all":
            clauses.append("visible_status=?")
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
        """按工作台可见状态和关键词统计匹配总数，供分页使用。"""
        where, params = self._email_filter(status, query)
        return self.conn.execute(
            f"SELECT COUNT(*) FROM {self._mail_overview()}{where}", params
        ).fetchone()[0]

    def get_emails(self, status: str = "all", query: str = "", limit: int = 200, offset: int = 0):
        """按收件时间倒序读取一页邮件，返回投递记录修正后的状态。"""
        where, params = self._email_filter(status, query)
        # 收件时间只精确到秒，同秒入库按 rowid 倒序，避免相邻页出现重复记录。
        rows = self.conn.execute(
            f"""
            SELECT * FROM {self._mail_overview()}{where}
            ORDER BY received_at DESC, sort_id DESC LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["status"] = item.pop("visible_status")
            item.pop("sort_id")
            result.append(item)
        return result

    def get_status_counts(self):
        """按工作台显示的状态汇总封数，返回状态到数量的映射。"""
        return {
            row["status"]: row["count"]
            for row in self.conn.execute(f"""
                SELECT visible_status AS status, COUNT(*) AS count
                FROM {self._mail_overview()} GROUP BY visible_status
            """).fetchall()
        }

    def get_email(self, message_id: str):
        """按 Message-ID 读取原始业务记录，找不到时返回 None。"""
        return self.conn.execute(
            "SELECT * FROM processed_emails WHERE message_id=?", (message_id,)
        ).fetchone()

    def get_stats(self):
        """返回按状态排序的邮件计数行，供统计列表展示。"""
        return self.conn.execute(f"""
            SELECT visible_status AS status, COUNT(*) AS count
            FROM {self._mail_overview()} GROUP BY visible_status
            ORDER BY status
        """).fetchall()

    def _has_delivery_ledger(self) -> bool:
        """判断当前库是否已建投递表，以兼容未记录投递流水的旧库。"""
        return (
            self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='outbound_deliveries'"
            ).fetchone()
            is not None
        )

    def get_history_for_sender(self, sender_email: str, limit: int = 5):
        """兼容按客户浏览记录的旧调用，排除没有投递凭证的历史草稿。"""
        agent_replies = ""
        if self._has_delivery_ledger():
            agent_replies = """OR (h.role='agent' AND EXISTS (
                    SELECT 1 FROM outbound_deliveries d
                    WHERE d.business_message_id=h.message_id AND d.status='accepted'
                      AND d.recipient=h.sender_email AND d.body=h.content
                ))"""
        return self.conn.execute(
            f"""
            SELECT h.* FROM conversation_history h
            LEFT JOIN processed_emails p ON p.message_id=h.message_id
            WHERE h.sender_email=? AND (h.role='customer' {agent_replies})
              AND NOT mail_excluded(h.sender_email, p.subject,
                  COALESCE(p.original_body, CASE WHEN h.role='customer' THEN h.content END), h.message_id)
            ORDER BY h.created_at DESC, h.id DESC LIMIT ?
            """,
            (sender_email, limit),
        ).fetchall()

    def get_reply_history(self, email, limit: int = 3) -> list[dict]:
        """按回复链读取同一客户的上下文，返回由早到晚的最近若干条消息。"""
        parent = (email.in_reply_to or "").strip().strip("<>")
        if not parent or not email.sender or not self._has_delivery_ledger():
            return []
        history = []
        visited = {email.message_id}
        # 客户可能直接回复我们的 SMTP Message-ID，也可能引用前一封客户来信。
        # 只信任账本已接受的最终正文，草稿文件、旧版会话记录都不能作为发送凭证。
        while parent and len(history) < limit:
            rows = self.conn.execute(
                """
                SELECT p.message_id, p.in_reply_to, p.subject, p.original_body, d.body,
                       mail_excluded(p.sender, p.subject, p.original_body, p.message_id) AS excluded
                  FROM processed_emails p
                  LEFT JOIN outbound_deliveries d
                    ON d.business_message_id=p.message_id AND d.status='accepted'
                   AND d.recipient=p.sender AND p.status='replied'
                 WHERE p.sender=? AND p.message_id IN (
                     SELECT ?
                     UNION SELECT business_message_id FROM outbound_deliveries
                            WHERE email_message_id IN (?,?) AND recipient=? AND status='accepted'
                 )
                 LIMIT 2
                """,
                (email.sender, parent, parent, f"<{parent}>", email.sender),
            ).fetchall()
            # 缺失、归属冲突、多个可能的父邮件或循环引用时停止，避免带入无关工单。
            if len(rows) != 1 or rows[0]["excluded"] or rows[0]["message_id"] in visited:
                break
            row = rows[0]
            visited.add(row["message_id"])
            if row["body"]:
                history.append({"role": "agent", "content": row["body"]})
            if len(history) < limit:
                text = f"[{row['subject'] or ''}]\n{row['original_body'] or ''}"
                history.append({"role": "customer", "content": text})
            parent = (row["in_reply_to"] or "").strip().strip("<>")
        return history[::-1]

    def count_customer_tickets(self, sender_email: str) -> int:
        """按发件地址统计历史工单总数，匹配时忽略地址大小写。"""
        return self.conn.execute(
            """SELECT COUNT(*) FROM processed_emails WHERE lower(sender) = lower(?)
               AND NOT mail_excluded(sender, subject, original_body, message_id)""",
            (sender_email.strip(),),
        ).fetchone()[0]

    def get_customer_history(self, sender_email: str, limit: int = 20):
        """返回指定客户的历史工单摘要，最新工单在前。"""
        return self.conn.execute(
            """
            SELECT message_id, subject, sender, received_at, first_processed_at, intent, sentiment, status,
                   replied_at, notes, original_body, in_reply_to, last_error, retry_count
            FROM processed_emails
            WHERE lower(sender) = lower(?)
              AND NOT mail_excluded(sender, subject, original_body, message_id)
            ORDER BY received_at DESC, rowid DESC
            LIMIT ?
        """,
            (sender_email.strip(), limit),
        ).fetchall()

    def support_overview(self):
        """每个原始邮件编号只取一条。用 EXISTS 避免多次收取或多条处理记录放大计数。"""
        tables = {
            row[0] for row in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        accounts = "SELECT lower(trim(value)) FROM app_settings WHERE key='mailbox_owner'"
        if "mail_jobs" in tables:
            accounts += " UNION SELECT DISTINCT lower(trim(account)) FROM mail_jobs"
        state = "m.visible_status"
        if "manual_tickets" in tables:
            state = """CASE WHEN m.visible_status='escalated' AND EXISTS (
                SELECT 1 FROM manual_tickets t WHERE t.message_id=m.message_id AND t.status='resolved'
            ) THEN 'resolved' ELSE m.visible_status END"""
        historical = "0"
        if {"mail_jobs", "mail_job_events"} <= tables:
            historical = """EXISTS (SELECT 1 FROM mail_jobs j
                JOIN mail_job_events e ON e.job_id=j.id AND e.event_type='historical_review'
                WHERE j.message_id=m.message_id)"""
        return self.conn.execute(f"""
            SELECT m.received_at, m.first_processed_at, m.intent, m.decision_trace,
                   mail_excluded(m.sender, m.subject, m.original_body, m.message_id) AS is_excluded,
                   {historical} AS historical, {state} AS status,
                   trim(COALESCE(m.sender,'')) <> ''
                       AND lower(trim(m.sender)) IN ({accounts}) AS is_self
            FROM {self._mail_overview(include_excluded=True)}
        """)

    def get_today_ticket_stats(self):
        """按本地日期汇总今日接收的工单。"""
        today = datetime.now().date().isoformat()
        rows = self.conn.execute(
            """
            SELECT status, intent, COUNT(*) AS count
            FROM processed_emails
            WHERE substr(received_at, 1, 10) = ?
              AND NOT mail_excluded(sender, subject, original_body, message_id)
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
        """读取持久化的运行设置，仅在键不存在时使用默认值。"""
        row = self.conn.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str):
        """新增或覆盖指定配置值，并提交本地更新时间。"""
        self.conn.execute(
            """
            INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, datetime('now','localtime'))
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
        """,
            (key, value),
        )
        self.conn.commit()

    def delete_emails(self, message_ids: list[str]) -> list[str]:
        """删除本地邮件和关联会话，尝试清理草稿文件，返回实际查到的邮件编号。"""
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
        """保存本次检索的命中依据和降级信息，供审核时回溯。"""
        self._write_mail(
            "UPDATE processed_emails SET retrieval_trace=? WHERE message_id=?",
            (json.dumps(trace, ensure_ascii=False), message_id),
        )

    def save_media_manifest(self, message_id: str, manifest: list[dict]):
        """保存图片、视频及衍生文件的索引，供工作台定位媒体。"""
        self._write_mail(
            "UPDATE processed_emails SET media_manifest=? WHERE message_id=?",
            (json.dumps(manifest, ensure_ascii=False), message_id),
        )

    def save_multimodal_trace(self, message_id: str, trace: dict):
        """保存媒体识别结果和诊断信息，供人工复核模型判断。"""
        self._write_mail(
            "UPDATE processed_emails SET multimodal_trace=? WHERE message_id=?",
            (json.dumps(trace, ensure_ascii=False), message_id),
        )

    def save_decision_trace(self, message_id: str, trace: dict, *, delivery_id: str = ""):
        """保存处置动作和判断依据，传入投递编号时一并用于写入校验。"""
        self._write_mail(
            "UPDATE processed_emails SET decision_trace=? WHERE message_id=?",
            (json.dumps(trace, ensure_ascii=False), message_id),
            message_id=message_id,
            delivery_id=delivery_id,
            outcome=trace.get("action", ""),
        )

    def save_attachment_manifest(self, message_id: str, manifest: list[dict]):
        """将附件清单与原邮件关联，供下载时查找文件信息。"""
        self._write_mail(
            "UPDATE processed_emails SET attachment_manifest=? WHERE message_id=?",
            (json.dumps(manifest, ensure_ascii=False), message_id),
        )

    @staticmethod
    def parse_retrieval_trace(row) -> dict:
        """解析检索记录，空值或 JSON 解码失败时返回空字典。"""
        try:
            return json.loads(row["retrieval_trace"] or "{}")
        except (json.JSONDecodeError, KeyError, TypeError):
            return {}

    @staticmethod
    def parse_media_manifest(row) -> list[dict]:
        """读取媒体清单，缺少有效列表时返回空列表。"""
        try:
            value = json.loads(row["media_manifest"] or "[]")
        except (json.JSONDecodeError, KeyError, TypeError):
            return []
        return value if isinstance(value, list) else []

    @staticmethod
    def parse_multimodal_trace(row) -> dict:
        """读取多模态识别记录，仅接受 JSON 对象。"""
        try:
            value = json.loads(row["multimodal_trace"] or "{}")
        except (json.JSONDecodeError, KeyError, TypeError):
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def parse_decision_trace(row) -> dict:
        """读取邮件处置依据，无法解析为对象时返回空字典。"""
        try:
            value = json.loads(row["decision_trace"] or "{}")
        except (json.JSONDecodeError, KeyError, TypeError):
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def parse_attachment_manifest(row) -> list[dict]:
        """读取附件列表，兼容没有附件记录的旧邮件。"""
        try:
            value = json.loads(row["attachment_manifest"] or "[]")
        except (json.JSONDecodeError, KeyError, TypeError):
            return []
        return value if isinstance(value, list) else []

    def save_conversation(self, sender_email: str, message_id: str, role: str, content: str):
        """追加一条带角色的会话消息，通过客户地址和邮件编号关联回复上下文。"""
        self._write_mail(
            """
            INSERT INTO conversation_history (sender_email, message_id, role, content)
            VALUES (?, ?, ?, ?)
        """,
            (sender_email, message_id, role, content),
        )
