"""收件过滤规则和可恢复的过滤箱。历史记录只改可见性，新原件恢复为人工工单。"""

import hashlib
import sqlite3
from contextlib import closing, contextmanager

from email_agent.domain.mail_address import validate_recipient
from email_agent.domain.mail_exclusion import (
    custom_keyword_matches,
    exclusion_reason,
    normalize_keyword,
)
from email_agent.infrastructure.mail_scope import _text, register_mail_scope


def filter_reason(conn: sqlite3.Connection, email) -> str:
    """收件前判断精确发件邮箱、内置规则及自定义关键词，名单不改变投递权限。"""
    address = (email.sender or "").strip().lower()
    keywords = []  # 生效中的规范化字面关键词
    for kind, value in conn.execute(
        """SELECT kind, value FROM mail_filter_rules
           WHERE removed_at IS NULL AND (kind='keyword' OR value=?)""",
        (address,),
    ):
        if kind == "allow":
            return ""
        if kind == "block":
            return "blocked_sender"
        keywords.append(value)
    builtin = exclusion_reason(address, email.subject, email.body_text, bulk=email.bulk)
    if (
        not builtin
        and keywords
        and custom_keyword_matches(email.subject, email.body_text, keywords)
    ):
        return "keyword"
    return builtin


def record_filtered(conn: sqlite3.Connection, job_id: str, message, reason: str) -> None:
    """在完成队列任务的同一事务中登记过滤摘要，不额外留存邮件正文和附件。"""
    conn.execute(
        """INSERT INTO mail_filter_records(job_id, sender, subject, reason)
           VALUES (?,?,?,?)""",
        (job_id, message.sender or "", (message.subject or "")[:512], reason),
    )


def _rule_value(kind: str, raw: str) -> str:
    """校验邮箱或关键词，拒绝通配符域名、控制字符及过短的宽泛匹配。"""
    if kind not in ("allow", "block", "keyword") or not isinstance(raw, str):
        raise ValueError("请选择名单类型并输入规则内容")
    if not raw.isprintable() or len(raw) > 254:
        raise ValueError("规则为空、过长或含控制字符")
    if kind == "keyword":
        term = normalize_keyword(raw)
        if not 2 <= len(term) <= 80 or not any(ch.isalnum() for ch in term):
            raise ValueError("请输入包含文字或数字的 2 至 80 字关键词")
        return term
    if "*" in raw or "?" in raw:
        raise ValueError("名单只接受完整邮箱，不支持通配符")
    try:
        return validate_recipient(raw.strip().lower())
    except ValueError:
        raise ValueError("请填写单个完整发件邮箱地址") from None


class MailFilterStore:
    """按当前工作台绑定的单一邮箱读取过滤箱、维护规则和恢复记录。"""

    def __init__(self, agent):
        """复用当前实例的邮箱绑定、原件暂存区及任务存储。"""
        self.agent = agent  # 当前工作台所属的邮件服务实例
        self.db_path = agent.db.db_path  # 业务库路径，独立连接避免跨线程互相提交

    @contextmanager
    def _connection(self, *, write=False):
        """读操作共享一个快照，写操作先取写锁再执行最新状态校验。"""
        with closing(sqlite3.connect(self.db_path, timeout=15)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            register_mail_scope(conn)
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn

    def rules(self) -> list[dict]:
        """按创建顺序倒序展示生效中的规则，保留已停用记录用于审计。"""
        with self._connection() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    """SELECT id, kind, value, created_at FROM mail_filter_rules
                       WHERE removed_at IS NULL ORDER BY id DESC"""
                )
            ]

    def add_rule(self, kind: str, value: str, actor: str) -> int:
        """创建新规则，避免同一邮箱同时存在于黑白名单或重复添加关键词。"""
        value = _rule_value(kind, value)
        with self._connection(write=True) as conn:
            if conn.execute(
                """SELECT 1 FROM mail_filter_rules WHERE removed_at IS NULL
                   AND value=? AND (kind='keyword')=(?='keyword')""",
                (value, kind),
            ).fetchone():
                raise ValueError("已存在相同关键词或邮箱，请先移除已有规则")
            return conn.execute(
                "INSERT INTO mail_filter_rules(kind,value,created_by) VALUES(?,?,?)",
                (kind, value, actor),
            ).lastrowid

    def remove_rule(self, rule_id: int, actor: str) -> None:
        """停用一条规则，不改变已经处理或过滤的邮件。"""
        if type(rule_id) is not int or not 0 < rule_id < 2**63:
            raise ValueError("规则编号无效")
        with self._connection(write=True) as conn:
            changed = conn.execute(
                """UPDATE mail_filter_rules SET removed_by=?, removed_at=datetime('now','localtime')
                   WHERE id=? AND removed_at IS NULL""",
                (actor, rule_id),
            )
            if not changed.rowcount:
                raise LookupError("规则已移除，请刷新")

    def list_filtered(self, page=1, page_size=20, query="") -> dict:
        """分页合并历史过滤记录和跳过的收件任务，正文与文件位置均不返回。"""
        account = self.agent.mail_jobs.account  # 任务仅允许从当前绑定邮箱读取
        with self._connection() as conn:
            # 旧程序没有保存跳过原因，仍列出原始任务便于找回。已有关联业务记录的
            # 重复任务跳过，避免同一 Message-ID 重复展示或覆盖既有处理结果。
            conn.create_function("filter_label", 3, _history_reason, deterministic=True)
            sql = """
                WITH box AS (
                    SELECT 'history' AS source, p.message_id AS id, p.sender, p.subject,
                           p.received_at, filter_label(p.sender,p.subject,p.original_body) AS reason,
                           1 AS recoverable
                    FROM processed_emails p
                    WHERE mail_excluded(p.sender,p.subject,p.original_body,p.message_id)
                    UNION ALL
                    SELECT 'job', j.id, COALESCE(f.sender,''), COALESCE(f.subject,''),
                           COALESCE(NULLIF(j.received_at,''),j.created_at),
                           COALESCE(f.reason,'legacy'), j.raw_path<>''
                    FROM mail_jobs j LEFT JOIN mail_filter_records f ON f.job_id=j.id
                    WHERE j.status='skipped_promotion' AND j.account=:account
                      AND NOT EXISTS (SELECT 1 FROM processed_emails p WHERE p.message_id=j.message_id)
                ) SELECT * FROM box WHERE :q='' OR instr(lower(subject),lower(:q))
                    OR instr(lower(sender),lower(:q))
            """
            params = {
                "account": account,  # 当前工作台绑定的收件邮箱
                "q": query,  # 主题或发件人查询条件
                "limit": page_size,  # 单页记录上限
                "offset": (page - 1) * page_size,  # 跳过前面已分页的记录
            }
            total = conn.execute("SELECT COUNT(*) FROM (" + sql + ")", params).fetchone()[0]
            rows = conn.execute(
                sql + " ORDER BY received_at DESC,source,id LIMIT :limit OFFSET :offset", params
            )
            return {
                "total": total,  # 满足搜索条件的过滤记录总数
                "items": [  # 当前页恢复所需的来源、唯一键以及便于识别的信头
                    {
                        **dict(row),
                        "recoverable": bool(row["recoverable"]),
                        "sender": _text(row["sender"]),
                        "subject": _text(row["subject"]),
                    }
                    for row in rows
                ],
            }

    def _selected(self, source: str, key: str):
        """服务端复核选择项；只为新件提取受限暂存区的本地原件。"""
        if source not in ("history", "job") or not isinstance(key, str) or not key.strip():
            raise ValueError("恢复来源或编号无效")
        if source == "history":
            return None, None
        with self._connection() as conn:
            job = self._get_job(conn, key)
        return job, self._parse_job(job)

    @staticmethod
    def _history(conn, key: str):
        """只允许读取和恢复仍在过滤箱的历史记录。"""
        row = conn.execute(
            """SELECT subject,sender,original_body FROM processed_emails
               WHERE message_id=? AND mail_excluded(sender,subject,original_body,message_id)""",
            (key,),
        ).fetchone()
        if not row:
            raise ValueError("过滤记录已变更，请刷新")
        return row

    def preview(self, source: str, key: str) -> dict:
        """按需读取纯文本供客服判断误拦，不展示附件或加载远程图像。"""
        _, email = self._selected(source, key)
        if source == "history":
            with self._connection() as conn:
                row = self._history(conn, key)
            subject, sender, body = (_text(item) for item in row)
        else:
            subject, sender, body = email.subject, email.sender, email.body_text
        return {
            "subject": subject,  # 可补齐早期未保留的过滤标题
            "sender": sender,  # 经解析的实际发件邮箱
            "body": body[:4000],  # 仅返回纯文本摘要，不返回原始 MIME 及附件
            "truncated": len(body) > 4000,  # 正文超长时提示核对原邮箱
        }

    def restore(self, source: str, key: str, actor: str) -> str:
        """按来源恢复单封邮件，不生成草稿、不执行投递，也不修改全局过滤规则。"""
        # 解析可能涉及大附件。先在写事务外核对原件，提交前再校验任务状态及摘要。
        job, email = self._selected(source, key)
        with self._connection(write=True) as conn:
            if source == "history":
                self._history(conn, key)
                message_id = key  # 旧信只恢复原来的可见性，保留原审核和投递状态
            else:
                current = self._get_job(conn, key)
                if tuple(current) != tuple(job):
                    raise ValueError("任务内容已变更，请刷新")
                self.agent.mail_jobs.restore_filtered_job(conn, key, email, actor)
                message_id = email.message_id  # 新件在同一事务中恢复到转人工队列
            conn.execute(
                """INSERT INTO mail_filter_inclusions(message_id,source,actor) VALUES(?,?,?)
                   ON CONFLICT(message_id) DO UPDATE SET source=excluded.source,actor=excluded.actor""",
                (message_id, source, actor),
            )
            return message_id

    def _get_job(self, conn, key):
        """确认任务归属当前绑定邮箱且没有同编号业务记录，拒绝冲突和重复恢复。"""
        row = conn.execute(
            """SELECT j.message_id,j.raw_path,j.raw_sha256,j.received_at,j.imap_uid
               FROM mail_jobs j WHERE j.id=? AND j.account=? AND j.status='skipped_promotion'
                 AND j.account=(SELECT value FROM app_settings WHERE key='mailbox_owner')
                 AND NOT EXISTS (SELECT 1 FROM processed_emails p WHERE p.message_id=j.message_id)""",
            (key, self.agent.mail_jobs.account),
        ).fetchone()
        if not row:
            raise ValueError("任务已恢复、所属邮箱不符或邮件编号冲突，请刷新")
        if not row["raw_path"]:
            raise ValueError("本地原件已过期，请在原邮箱查看")
        return row

    def _parse_job(self, row):
        """仅从受限暂存区读取原件，核对摘要和 Message-ID，保留服务器时间。"""
        try:
            raw = self.agent.raw_spool.read(row["raw_path"])
            if hashlib.sha256(raw).hexdigest() != row["raw_sha256"]:
                raise ValueError
            message = self.agent.worker.parse_raw_email(raw)
            if message.message_id != row["message_id"]:
                raise ValueError
        except (OSError, ValueError, LookupError, RecursionError):
            raise ValueError("无法读到完整可信的本地原件，请前往原邮箱核实") from None
        message.received_at = row["received_at"] or message.received_at
        message.imap_uid = str(row["imap_uid"])
        return message


def _history_reason(sender, subject, body) -> str:
    """从历史表可用的文本或字节字段还原过滤原因。"""
    return exclusion_reason(_text(sender), _text(subject), _text(body))
