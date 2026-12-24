"""人工工单的 SQLite 存储。邮件的转人工标记与人工处理状态分别维护。"""

import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta

from email_agent.domain.tickets import STATES, TicketAction, TicketConflict, clean_text
from email_agent.infrastructure.mail_scope import register_mail_scope

__all__ = ["TicketConflict", "TicketStore"]

# 老邮件未记录首次处理时间时不推断收件时间。SQLite 可能容忍无效日期，
# 校验整秒部分，人工转交时保留任务库的六位微秒，避免 SQLite 四舍五入跨秒。
_FIRST_PROCESSED = """
    CASE WHEN datetime(substr(p.first_processed_at,1,19), '+0 seconds')
                    = substr(p.first_processed_at,1,19)
              AND (length(p.first_processed_at)=19 OR
                   substr(p.first_processed_at,20) GLOB '.[0-9][0-9][0-9][0-9][0-9][0-9]')
         THEN p.first_processed_at END
"""
# 人工工单表尚未建立时，从转人工邮件的首次处理时间开始计算待认领时长。
_UNASSIGNED = f"""
    WITH tickets AS (
        SELECT p.message_id, p.sender, {_FIRST_PROCESSED} AS followup_since
        FROM processed_emails p WHERE p.status='escalated'
          AND NOT mail_excluded(p.sender, p.subject, p.original_body, p.message_id)
    )
"""
# 合并邮件和人工操作记录，按当前状态选择跟进计时起点。
# 已有人跟进的工单保留在队列中，避免规则变更打断处理或丢失历史操作入口。
_TICKETS = f"""
    WITH source AS (
        SELECT p.message_id, p.subject, p.sender,
               {_FIRST_PROCESSED} AS created_at,
               COALESCE(t.status, 'unassigned') AS status,
               COALESCE(t.assignee, '') AS assignee,
               COALESCE(t.version, 0) AS version,
               t.updated_at AS last_action_at, t.resolved_at, t.started_at
        FROM processed_emails p
        LEFT JOIN manual_tickets t ON t.message_id=p.message_id
        WHERE p.status='escalated'
          AND (t.message_id IS NOT NULL OR NOT mail_excluded(p.sender, p.subject, p.original_body, p.message_id))
    ), tickets AS (
        SELECT message_id, subject, sender, status, assignee, version, created_at, resolved_at,
               COALESCE(last_action_at, created_at) AS updated_at,
               CASE WHEN status='unassigned' THEN created_at
                    WHEN status='in_progress' THEN started_at END AS followup_since
        FROM source
    )
"""
# 列表和详情共用的字段，只有存在有效跟进起点且达到时限才标记为超时。
_FIELDS = """
    message_id, subject, sender, status, assignee, version, created_at, updated_at, resolved_at,
    COALESCE(followup_since <= :cutoff, 0) AS overdue
"""


def _cutoff(now: datetime) -> str:
    """计算本地时间往前 24 小时的跟进截止点。"""
    return (now - timedelta(hours=24)).isoformat(" ", timespec="microseconds")


def _ticket(row: sqlite3.Row) -> dict:
    """将工单查询结果转成字典，并将 SQLite 的超时标记转换为布尔值。"""
    return dict(row, overdue=bool(row["overdue"]))


class TicketStore:
    """管理转人工邮件的负责人、跟进进度和按版本保存的操作历史。"""

    def __init__(self, db, clock=None):
        """初始化人工工单数据和历史表，可指定跟进计时使用的时钟。"""
        # 工单与原邮件共享的业务库，通过 Message-ID 关联。
        self.db = db
        # 计算超时状态和记录人工操作时间所用的本地时钟。
        self.clock = clock or datetime.now
        self._init_schema()

    @contextmanager
    def _connect(self, *, write=False):
        """按读写模式开启工单事务，退出时自动提交或回滚并关闭连接。"""
        # 列表统计和分页读取同一快照。修改时先获取写锁，再判断版本及来源状态。
        with closing(sqlite3.connect(self.db.db_path, timeout=15)) as conn, conn:
            register_mail_scope(conn)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn

    def _init_schema(self):
        """建立工单表、操作历史表及原邮件变更时使用的清理触发器。"""
        with closing(sqlite3.connect(self.db.db_path, timeout=15)) as conn, conn:
            # 原有的邮件库连接未必启用外键。删除邮件或同 ID 替换原件时，
            # 由触发器清理该邮件的处理状态和备注，避免新工单继承旧记录。
            # version 标识最新操作版本，started_at 记录本轮跟进起点，resolved_at 记录结案时间。
            conn.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS manual_tickets (
                    message_id TEXT PRIMARY KEY REFERENCES processed_emails(message_id) ON DELETE CASCADE,
                    status TEXT NOT NULL CHECK(status IN ('unassigned','in_progress','waiting_customer','resolved')),
                    assignee TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    started_at TEXT,
                    resolved_at TEXT
                );
                CREATE INDEX IF NOT EXISTS ix_manual_tickets_assignee
                    ON manual_tickets(assignee, status);
                CREATE TABLE IF NOT EXISTS manual_ticket_history (
                    message_id TEXT NOT NULL REFERENCES manual_tickets(message_id) ON DELETE CASCADE,
                    version INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    note TEXT NOT NULL,
                    assignee TEXT NOT NULL,
                    from_status TEXT NOT NULL,
                    to_status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(message_id, version)
                );
                CREATE TRIGGER IF NOT EXISTS manual_ticket_cleanup_delete
                    AFTER DELETE ON processed_emails
                    BEGIN
                        DELETE FROM manual_ticket_history WHERE message_id=OLD.message_id;
                        DELETE FROM manual_tickets WHERE message_id=OLD.message_id;
                    END;
                CREATE TRIGGER IF NOT EXISTS manual_ticket_cleanup_insert
                    AFTER INSERT ON processed_emails
                    BEGIN
                        DELETE FROM manual_ticket_history WHERE message_id=NEW.message_id;
                        DELETE FROM manual_tickets WHERE message_id=NEW.message_id;
                    END;
            """)

    def list_tickets(self, status="open", page=1, page_size=20, query="", assignee=""):
        """分页查询人工工单，并返回相同负责人及关键词条件下的各状态数量。"""
        if status not in (*STATES, "open", "all", "overdue"):
            raise ValueError("无效的工单筛选状态")
        if type(page) is not int or type(page_size) is not int or not 1 <= page_size <= 100:
            raise ValueError("分页参数无效，每页最多 100 条")
        if page < 1 or (page - 1) * page_size > 2**63 - 1:
            raise ValueError("页码超出范围")
        params = {
            "cutoff": _cutoff(self.clock()),
            "query": clean_text(query, "搜索内容", 200),
            "assignee": clean_text(assignee, "负责人", 64),
            "status": status,
            "limit": page_size,
            "offset": (page - 1) * page_size,
        }
        # 状态标签统计随负责人和关键词变化，切换标签时仍可看到其他状态的数量。
        filtered = """
            FROM tickets
            WHERE (:assignee='' OR assignee=:assignee)
              AND (:query='' OR instr(lower(subject), lower(:query))
                   OR instr(lower(sender), lower(:query)) OR instr(lower(message_id), lower(:query)))
        """
        selector = {
            "open": "status<>'resolved'",
            "all": "1",
            "overdue": "followup_since <= :cutoff",
        }.get(status, "status=:status")
        with self._connect() as conn:
            counts = dict.fromkeys(STATES, 0)
            counts["overdue"] = 0
            for row in conn.execute(
                _TICKETS
                + "SELECT status, COUNT(*), COUNT(*) FILTER (WHERE followup_since <= :cutoff) "
                + filtered
                + " GROUP BY status",
                params,
            ):
                counts[row[0]] = row[1]
                counts["overdue"] += row[2]
            counts["all"] = sum(counts[state] for state in STATES)
            counts["open"] = counts["all"] - counts["resolved"]
            rows = conn.execute(
                _TICKETS
                + "SELECT "
                + _FIELDS
                + filtered
                + " AND "
                + selector
                + " ORDER BY updated_at DESC, message_id LIMIT :limit OFFSET :offset",
                params,
            )
            return {
                "tickets": [_ticket(row) for row in rows],
                "total": counts[status],
                "counts": counts,
            }

    @staticmethod
    def _read(conn, message_id, now, *, history):
        """从当前事务读取已转人工的邮件，按需附上按版本倒序排列的操作历史。"""
        row = conn.execute(
            _TICKETS + "SELECT " + _FIELDS + " FROM tickets WHERE message_id=:message_id",
            {"message_id": message_id, "cutoff": _cutoff(now)},
        ).fetchone()
        if not row:
            raise LookupError("邮件不存在或未转人工")
        ticket = _ticket(row)
        if history:
            events = conn.execute(
                """
                SELECT version, action, actor, note, assignee, from_status, to_status, created_at
                FROM manual_ticket_history WHERE message_id=? ORDER BY version DESC
                """,
                (message_id,),
            )
            ticket["history"] = [dict(event) for event in events]
        return ticket

    def get_ticket(self, message_id):
        """按原邮件编号读取工单详情和完整操作历史。"""
        with self._connect() as conn:
            return self._read(conn, message_id, self.clock(), history=True)

    def update_ticket(self, message_id, *, action, actor, version, note="", assignee=""):
        """按提交版本校验变更，在同一事务内更新负责人、计时状态和操作历史。"""
        change = TicketAction.validate(action, actor, version, note, assignee)
        with self._connect(write=True) as conn:
            now = self.clock()
            previous = self._read(conn, message_id, now, history=False)
            status, owner = change.apply(
                previous["status"], previous["assignee"], previous["version"]
            )
            timestamp = now.isoformat(" ", timespec="microseconds")
            # 仅接手、恢复或重开会启动新的 24 小时计时。备注保留原时钟和结案时间。
            conn.execute(
                """
                INSERT INTO manual_tickets
                    (message_id,status,assignee,version,updated_at,started_at,resolved_at)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(message_id) DO UPDATE SET
                    status=excluded.status, assignee=excluded.assignee, version=excluded.version,
                    updated_at=excluded.updated_at,
                    started_at=CASE WHEN ?='note' THEN started_at ELSE excluded.started_at END,
                    resolved_at=CASE WHEN ?='note' THEN resolved_at ELSE excluded.resolved_at END
                """,
                (
                    message_id,
                    status,
                    owner,
                    version + 1,
                    timestamp,
                    timestamp if status == "in_progress" else None,
                    timestamp if status == "resolved" else None,
                    action,
                    action,
                ),
            )
            conn.execute(
                """
                INSERT INTO manual_ticket_history
                    (message_id, version, action, actor, note, assignee, from_status, to_status, created_at)
                VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (
                    message_id,
                    version + 1,
                    action,
                    change.actor,
                    change.note,
                    owner,
                    previous["status"],
                    status,
                    timestamp,
                ),
            )
            return self._read(conn, message_id, now, history=True)

    @staticmethod
    def overdue_since(conn, job_floor: int, now: datetime) -> list[tuple[str, str]]:
        """只读调用方事务的快照。跟进起点作为本次超时的去重标识，不向群里发送。"""
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not {"mail_jobs", "processed_emails", "outbound_deliveries"} <= tables:
            return []
        # 监控进程有可能先于工作台启动。尚无操作记录时，转人工邮件都处于待认领状态。
        register_mail_scope(conn)
        source = _TICKETS if "manual_tickets" in tables else _UNASSIGNED
        rows = conn.execute(
            source
            + """
            SELECT t.message_id, t.followup_since
            FROM tickets t JOIN mail_jobs j ON j.message_id=t.message_id
            WHERE t.followup_since<=:cutoff AND j.rowid>:floor AND j.status='escalated'
              AND j.folder='INBOX' AND j.imap_uid>0 AND j.message_id<>''
              AND lower(trim(t.sender))<>lower(trim(j.account))
              AND NOT EXISTS (SELECT 1 FROM mail_jobs earlier
                  WHERE earlier.message_id=j.message_id AND earlier.rowid<j.rowid)
              AND NOT EXISTS (SELECT 1 FROM outbound_deliveries d
                  WHERE d.business_message_id=t.message_id
                    AND d.status IN ('prepared','sending','uncertain','accepted'))
            ORDER BY j.rowid
            """,
            {"cutoff": _cutoff(now), "floor": job_floor},
        )
        return [(row[0], row[1]) for row in rows]
