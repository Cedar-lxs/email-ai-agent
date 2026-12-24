"""让历史查询在分页、统计前应用与新邮件相同的排除规则。"""

import sqlite3

from email_agent.domain.mail_exclusion import exclusion_reason


def init_mail_filters(conn: sqlite3.Connection) -> None:
    """初始化新收件规则、被跳过的任务摘要和按邮件编号维护的单封放行记录。"""
    conn.executescript("""
        -- id 是稳定的规则编号。kind 为 allow、block 或 keyword，value 为完整邮箱或字面关键词。
        -- created_by / created_at 为创建人及创建时间，removed_by / removed_at 记录停用人和时间。
        CREATE TABLE IF NOT EXISTS mail_filter_rules (
            id INTEGER PRIMARY KEY,
            kind TEXT NOT NULL CHECK (kind IN ('allow','block','keyword')),
            value TEXT NOT NULL,
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            removed_by TEXT,
            removed_at TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS ix_active_mail_filter
            ON mail_filter_rules(value,kind) WHERE removed_at IS NULL;
        -- job_id 关联收件任务。sender、subject、reason 分别保存发件地址、主题和原始过滤原因，
        -- 过滤箱不重复保存邮件正文或附件，原件沿用队列的保留期。
        CREATE TABLE IF NOT EXISTS mail_filter_records (
            job_id TEXT PRIMARY KEY,
            sender TEXT NOT NULL,
            subject TEXT NOT NULL,
            reason TEXT NOT NULL
        );
        -- message_id 唯一定位放行的邮件，source 区分人工恢复和新件白名单放行，
        -- actor 和 created_at 记录审核人或白名单创建人及放行时间。
        CREATE TABLE IF NOT EXISTS mail_filter_inclusions (
            message_id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            actor TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );
        -- 白名单仅在新件首次入库时生效，后续停用不隐藏已处理邮件。
        CREATE TRIGGER IF NOT EXISTS include_new_allowed_mail AFTER INSERT ON processed_emails
        BEGIN
            INSERT OR IGNORE INTO mail_filter_inclusions(message_id,source,actor)
            SELECT NEW.message_id, 'allow', created_by FROM mail_filter_rules
            WHERE kind='allow' AND value=lower(trim(NEW.sender)) AND removed_at IS NULL;
        END;
        CREATE TRIGGER IF NOT EXISTS clear_mail_filter_inclusion AFTER DELETE ON processed_emails
        BEGIN
            DELETE FROM mail_filter_inclusions WHERE message_id=OLD.message_id;
        END;
    """)


def _text(value) -> str:
    """旧库可能保留了二进制正文，不能让单行类型异常中断整页查询。"""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value if isinstance(value, str) else ""


def _mail_excluded(sender, subject, body) -> bool:
    """历史库没有群发邮件头，依据留存的发件人、标题和正文判断。"""
    return bool(exclusion_reason(_text(sender), _text(subject), _text(body)))


def register_mail_scope(conn: sqlite3.Connection) -> None:
    """注册连接级查询函数，兼容只读连接，不改写历史邮件。"""
    if conn.execute(
        "SELECT 1 FROM pragma_function_list WHERE name='mail_excluded' AND narg=4"
    ).fetchone():
        return
    # 旧库的只读报表也可用，无需迁移数据库。
    has_overrides = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mail_filter_inclusions'"
        ).fetchone()
        is not None
    )

    def excluded(sender, subject, body, message_id):
        """只对命中历史规则的邮件按主键检查放行记录，与当前查询共享快照。"""
        if not _mail_excluded(sender, subject, body):
            return False
        return (
            not has_overrides
            or conn.execute(
                "SELECT 1 FROM mail_filter_inclusions WHERE message_id=?", (message_id,)
            ).fetchone()
            is None
        )

    conn.create_function("mail_excluded", 3, _mail_excluded, deterministic=True)
    conn.create_function("mail_excluded", 4, excluded)
