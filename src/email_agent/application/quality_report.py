"""按首次处理日期统计 AI 的处理结果和知识缺口，不输出客户内容。"""

import json
import sqlite3
from collections import Counter
from datetime import date, timedelta

from email_agent.application.decision_audit import BLOCKING_REASONS, DECISION_ACTIONS
from email_agent.infrastructure.mail_scope import register_mail_scope


def quality_report(
    conn: sqlite3.Connection, config: dict, *, days: int = 7, today: date | None = None
) -> dict:
    """所有计数均按邮件去重。同一封邮件可能有多个阻断原因。"""
    if type(days) is not int or not 1 <= days <= 365:
        raise ValueError("统计天数应为 1 到 365 的整数")
    today = today or date.today()
    start = today - timedelta(days=days - 1)
    workflow = config.get("workflow", {})
    intents = set(workflow.get("auto_reply_types", []))
    intents.update(workflow.get("always_human_types", []))
    intents.update(config.get("web_search", {}).get("allowed_intents", []))
    actions, reasons, gaps = Counter(), Counter(), Counter()
    unknown_time = unclassified = web_search = 0
    register_mail_scope(conn)
    rows = conn.execute(
        """
        SELECT date(first_processed_at) AS day, decision_trace
        FROM processed_emails
        WHERE status NOT IN ('skipped_self', 'skipped_promotion')
          AND (date(first_processed_at) BETWEEN ? AND ? OR date(first_processed_at) IS NULL)
          AND NOT mail_excluded(sender, subject, original_body, message_id)
        """,
        (start.isoformat(), today.isoformat()),
    )
    for day, raw in rows:
        if not day:
            unknown_time += 1
            continue
        try:
            trace = json.loads(raw or "{}")
        except (TypeError, ValueError, RecursionError):
            trace = {}
        action = trace.get("action") if isinstance(trace, dict) else None
        if action in ("skipped_self", "skipped_promotion"):
            continue
        if not isinstance(action, str) or action not in DECISION_ACTIONS or action == "unknown":
            unclassified += 1
            continue
        actions[action] += 1
        web_search += int(trace.get("used_web_search") is True)
        codes = trace.get("blocking_reasons")
        if not isinstance(codes, list):
            continue
        # 只接受已知代码。敏感业务、地址核验、无检索需求都可能导致零命中。
        valid = {c for c in codes if isinstance(c, str) and c in BLOCKING_REASONS}
        reasons.update(valid)
        if "missing_knowledge" in valid:
            intent = trace.get("intent")
            category = intent if isinstance(intent, str) and intent in intents else "未分类"
            gaps[category] += 1
    return {
        # 首次处理日期的统计区间，包含起止两天。
        "from_date": start.isoformat(),
        "to_date": today.isoformat(),
        # 区间内有效动作和无法分类的样本之和，不含处理时间未知的记录。
        "sample_size": sum(actions.values()) + unclassified,
        "unclassified": unclassified,
        # 无法确定首次处理日期的邮件跨时间范围单独计数。
        "unknown_time": unknown_time,
        "actions": dict(actions.most_common()),
        "reasons": dict(reasons.most_common()),
        # 仅将明确标记为知识不足的邮件按意图归类。
        "knowledge_gaps": dict(gaps.most_common()),
        # 已分类样本中实际使用过外部搜索的邮件数。
        "web_search": web_search,
    }
