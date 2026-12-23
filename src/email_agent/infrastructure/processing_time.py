"""按旧版入库记录和任务执行历史，显式恢复可验证的首次处理时间。"""

import sqlite3


def repair_first_processed_at(
    conn: sqlite3.Connection, *, apply: bool = False, status: str | None = "draft_ready"
) -> dict[str, int]:
    """按状态核对历史首次处理时间。默认预览待审草稿，status=None 核对全部。

    旧版首次入库时将本地时间写入 received_at，紧接着记录客户会话。
    只有两者精确到秒相同且落在同一任务的一次实际处理期间，才恢复原值。
    证据不足的记录保留空值。原收件时间、草稿及投递状态均不改动。
    """
    if not isinstance(apply, bool):
        raise ValueError("是否写入必须明确指定为布尔值")
    if conn.in_transaction:
        raise ValueError("请使用无未提交更改的独立数据库连接")
    with conn:
        # 正式执行时重新核对证据并锁定写入，避免预览后审核结果发生变化。
        conn.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        missing = conn.execute(
            """SELECT COUNT(*) FROM processed_emails
               WHERE COALESCE(trim(first_processed_at),'')=''
                 AND (:status IS NULL OR status=:status)""",
            {"status": status},
        ).fetchone()[0]
        rows = _legacy_processing_times(conn, status) if missing else []
        updated = 0
        if apply and rows:
            updated = conn.executemany(
                """UPDATE processed_emails SET first_processed_at=?
                   WHERE rowid=? AND COALESCE(trim(first_processed_at),'')=''""",
                rows,
            ).rowcount
        return {
            "missing": missing,
            "eligible": len(rows),
            "updated": updated,
            "unresolved": missing - len(rows),
        }


def _legacy_processing_times(conn: sqlite3.Connection, status: str | None):
    """查找能由客户会话时间和单次领取记录共同证实的旧版首次处理时间。"""
    # 只部署过旧收件模块的库可能尚无任务表、事件表或独立的收件日期列。
    if not conn.execute("""
        SELECT 1 FROM pragma_table_info('mail_jobs') WHERE name='received_at'
          AND EXISTS (SELECT 1 FROM sqlite_master WHERE type='table' AND name='mail_job_events')
    """).fetchone():
        return []
    # 逐次配对领取与退出处理的事件，不能用首次领取到最终完成的整个时间段，
    # 否则重试等待期也会被算成实际处理时间。多个任务或客户无法唯一归属则跳过。
    return conn.execute(
        """
        WITH steps AS (
            SELECT job_id, event_type, to_status, substr(created_at,1,19) AS started,
                   LEAD(from_status) OVER attempt AS next_state,
                   LEAD(substr(created_at,1,19)) OVER attempt AS finished
            FROM mail_job_events
            WHERE event_type='claimed' OR from_status='processing'
            WINDOW attempt AS (PARTITION BY job_id ORDER BY id)
        ), customer AS (
            SELECT message_id, MIN(created_at) AS entered, MIN(sender_email) AS sender
            FROM conversation_history WHERE role='customer'
            GROUP BY message_id
            HAVING COUNT(*)=COUNT(created_at) AND COUNT(*)=COUNT(sender_email)
               AND MIN(sender_email)=MAX(sender_email) AND MIN(sender_email)<>''
        )
        SELECT h.entered, p.rowid FROM processed_emails p
        JOIN customer h ON h.message_id=p.message_id AND h.sender=p.sender
        JOIN mail_jobs j ON j.message_id=p.message_id
        WHERE COALESCE(trim(p.first_processed_at),'')=''
          AND (:status IS NULL OR p.status=:status)
          AND h.entered=p.received_at AND datetime(h.entered,'+0 seconds')=h.entered
          AND j.imap_uid>0 AND j.folder='INBOX' AND COALESCE(j.received_at,'')=''
          AND NOT EXISTS (SELECT 1 FROM mail_jobs other
                          WHERE other.message_id=p.message_id AND other.id<>j.id)
          AND EXISTS (SELECT 1 FROM steps s
                      WHERE s.job_id=j.id AND s.event_type='claimed'
                        AND s.to_status='processing' AND s.next_state='processing'
                        AND h.entered BETWEEN datetime(s.started) AND datetime(s.finished))
        """,
        {"status": status},
    ).fetchall()
