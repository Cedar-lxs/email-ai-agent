"""按邮件编号记录可追溯的人工反馈，独立于草稿审核和发信事务。"""

import sqlite3
from contextlib import closing, contextmanager

from email_agent.infrastructure.mail_scope import register_mail_scope

# 稳定标识映射到页面名称和汇总分组；其他渠道处理不代表回答错误。
_LABELS = {
    "correct": ("完全正确", "answer"),
    "partial": ("部分正确", "answer"),
    "incorrect": ("回答错误", "answer"),
    "model_error": ("产品型号错误", "answer"),
    "knowledge_gap": ("知识库资料不足", "answer"),
    "unprofessional": ("回复不够专业", "answer"),
    "routing_correct": ("分流正确", "routing"),
    "classification_error": ("邮件分类错误", "routing"),
    "misunderstood": ("客户问题理解错误", "routing"),
    "handled_elsewhere": ("已通过其他渠道处理", "external"),
}
# 转人工可能没有生成任何回复，此时仅评价分流或登记已通过其他渠道处理。
_ELIGIBLE = ("draft_ready", "replied", "rejected", "escalated")
# 按当前过滤规则排除广告、平台通知，保留经人工恢复的邮件。
_VISIBLE = "NOT mail_excluded(p.sender, p.subject, p.original_body, p.message_id)"


class FeedbackConflict(Exception):
    """页面中的反馈或邮件状态已经过期，禁止覆盖其他人的操作。"""


class FeedbackStore:
    """按邮件追加评价版本，读取最近修改并按每封邮件的最新标签汇总。"""

    def __init__(self, db):
        """复用邮件数据库路径，工作台启动时按需建表，不改写历史邮件。"""
        self.db_path = db.db_path  # 当前邮箱使用的 SQLite 文件路径。
        with closing(sqlite3.connect(self.db_path, timeout=15)) as conn, conn:
            # 旧版数据库连接可能未启用外键，删除或替换原件时需同步清理评价。
            conn.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS mail_feedback (
                    message_id TEXT NOT NULL REFERENCES processed_emails(message_id)
                        ON DELETE CASCADE,  -- 关联原始邮件
                    version INTEGER NOT NULL,  -- 同封邮件的评价版本，从 1 递增
                    status TEXT NOT NULL,      -- 提交评价时邮件所处的业务状态
                    code TEXT NOT NULL,        -- 单选的主要反馈标签
                    note TEXT NOT NULL,        -- 选填的内部说明，不写入邮件正文
                    actor TEXT NOT NULL,       -- 已通过认证的操作账号
                    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')), -- 提交时间
                    PRIMARY KEY (message_id, version)
                );
                CREATE TRIGGER IF NOT EXISTS mail_feedback_cleanup_delete
                    AFTER DELETE ON processed_emails
                    BEGIN
                        DELETE FROM mail_feedback WHERE message_id=OLD.message_id;
                    END;
                CREATE TRIGGER IF NOT EXISTS mail_feedback_cleanup_insert
                    AFTER INSERT ON processed_emails
                    BEGIN
                        DELETE FROM mail_feedback WHERE message_id=NEW.message_id;
                    END;
                COMMIT;
            """)

    @contextmanager
    def _connect(self, *, write=False):
        """每次请求独立连接，写入先加锁，使版本检查和新增记录处于同一事务。"""
        with closing(sqlite3.connect(self.db_path, timeout=15)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            register_mail_scope(conn)
            yield conn

    @staticmethod
    def _detail(conn, message_id):
        """返回当前反馈和最近五条旧版本。未评价时版本号为 0。"""
        mail = conn.execute(
            f"SELECT p.status FROM processed_emails p WHERE p.message_id=? AND {_VISIBLE}",
            (message_id,),
        ).fetchone()
        if not mail or mail["status"] not in _ELIGIBLE:
            raise LookupError("邮件不存在或当前不可评价")
        rows = conn.execute(
            """SELECT version, status, code, note, actor, created_at FROM mail_feedback
               WHERE message_id=? ORDER BY version DESC LIMIT 6""",
            (message_id,),
        )
        # 标签名称按显示时的词表提供，历史记录继续保留原始代码。
        events = [dict(row, label=_LABELS[row["code"]][0]) for row in rows]
        return {
            "status": mail["status"],  # 提交时回传，防止页面过期后评价另一种处理状态。
            "version": events[0]["version"] if events else 0,  # 乐观锁版本。
            "current": events[0] if events else None,  # 当前生效的唯一评价。
            "history": events[1:],  # 以提交时间倒序展示旧评价。
            "options": [  # 由后端统一提供可选标签和中文名称。
                {"code": code, "label": name}
                for code, (name, category) in _LABELS.items()
                if mail["status"] != "escalated" or category != "answer"
            ],
        }

    def get(self, message_id: str):
        """在同一数据库快照内读取邮件状态和人工评价。"""
        with self._connect() as conn:
            return self._detail(conn, message_id)

    def save(self, message_id: str, *, status: str, version: int, code: str, note: str, actor: str):
        """校验当前版本、反馈类别及备注，追加一条记录，不操作工单或投递。"""
        if type(version) is not int or version < 0 or status not in _ELIGIBLE:
            raise ValueError("请刷新页面后再评价")
        if not isinstance(note, str) or len(note) > 500 or not note.replace("\n", "").isprintable():
            raise ValueError("备注只允许输入 500 字以内的文本")
        with self._connect(write=True) as conn:
            previous = self._detail(conn, message_id)
            if status != previous["status"] or version != previous["version"]:
                raise FeedbackConflict("邮件或反馈已更新，请刷新后核对")
            if code not in [option["code"] for option in previous["options"]]:
                raise ValueError("请选择适用于当前邮件的反馈标签")
            conn.execute(
                """INSERT INTO mail_feedback(message_id, version, status, code, note, actor)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (message_id, version + 1, status, code, note.strip(), actor),
            )
            return self._detail(conn, message_id)

    def summary(self):
        """对可见邮件按最新版本去重计数，统计结果不包含身份、备注和原始邮件。"""
        with self._connect() as conn:
            amounts = dict(
                conn.execute(f"""
                WITH latest AS (
                    SELECT message_id, MAX(version) AS version FROM mail_feedback GROUP BY message_id
                )
                SELECT f.code, COUNT(*) FROM latest
                JOIN mail_feedback f USING (message_id, version)
                JOIN processed_emails p ON p.message_id=f.message_id
                WHERE {_VISIBLE}
                GROUP BY f.code
            """)
            )
        counts = {"answer": 0, "routing": 0, "external": 0}  # 回复、分流、其他渠道分别计数。
        labels = []  # 各标签的名称和命中封数，保留零样本以便图表稳定展示。
        for code, (label, category) in _LABELS.items():
            count = amounts.get(code, 0)
            counts[category] += count
            labels.append({"code": code, "label": label, "category": category, "count": count})
        return {"total": sum(counts.values()), "counts": counts, "labels": labels}
