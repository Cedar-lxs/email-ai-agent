"""只按日期、问题类型和处理状态汇总，工作台与离线图表使用同一份统计口径。"""

from collections import Counter
from datetime import datetime

from email_agent.domain.support_types import SUPPORT_TYPES, TECHNICAL_TYPES, normalize_intent

# 将转人工的首项阻断原因转换为图表使用的中文标签。
_REASONS = {
    "recipient_unverified": "收件地址待核实",
    "business_or_high_risk": "业务或风险需核实",
    "filter_restored": "从过滤箱恢复",
    "translation_failed": "翻译失败",
    "missing_knowledge": "知识不足",
    "reply_generation_failed": "回复生成失败",
    "visual_risk": "图片风险",
    "processing_failure": "处理异常",
    "product_conflict": "型号或规格冲突",
    "media_processing_error": "媒体处理失败",
    "attachment_processing_error": "附件处理失败",
}

# 统一邮件、工单和投递状态的展示名称，合并含义相同的状态。
_STATUS = {
    "draft_ready": "待审核",
    "replied": "已回复",
    "escalated": "转人工",
    "resolved": "已结案",
    "rejected": "已拒绝",
    "failed": "处理失败",
    "awaiting_confirmation": "投递待确认",
    "uncertain": "投递待确认",
    "prepared": "待发送",
    "sending": "发送中",
    "pending": "待处理",
}


def _date(value):
    """将带时区的时间转换为本地日期，缺失或无效时返回 None。"""
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if timestamp.tzinfo:
            timestamp = timestamp.astimezone()
        return timestamp.date().isoformat()
    except (ValueError, OverflowError, OSError):
        return None


class SupportAnalytics:
    """按来信日期、问题类型、处理状态和转人工原因汇总售后量。"""

    def __init__(self, db, clock=None):
        """指定统计数据来源和报表生成时钟。"""
        # 提供售后概览记录及决策摘要解析。
        self.db = db
        # 决定报表统计日和生成时间。
        self.clock = clock or datetime.now

    def summary(self) -> dict:
        """排除自发、重复及过期邮件，按收件日期汇总，缺失时使用首次处理日期。"""
        now = self.clock()
        counts = Counter()
        excluded = fallback_dates = unknown_dates = 0
        for row in self.db.support_overview():
            if (
                row["is_self"]
                or row["is_excluded"]
                or row["status"]
                in {"skipped_self", "duplicate", "skipped_stale", "skipped_promotion"}
            ):
                excluded += 1
                continue
            day = _date(row["received_at"])
            if not day:
                day = _date(row["first_processed_at"])
                fallback_dates += int(day is not None)
                unknown_dates += int(day is None)
            intent = normalize_intent(row["intent"])
            state = _STATUS.get(row["status"], "其他状态")
            reason = ""
            if state == "转人工":
                if row["historical"]:
                    reason = "历史转交复核"
                else:
                    codes = self.db.parse_decision_trace(row).get("blocking_reasons")
                    first = codes[0] if isinstance(codes, list) and codes else None
                    reason = _REASONS.get(str(first), "原因未记录")
            counts[day, intent, state, reason] += 1
        return {
            "as_of": now.date().isoformat(),
            "generated_at": now.strftime("%Y-%m-%d %H:%M"),
            "excluded": excluded,
            # 缺少有效收件日期但能由首次处理时间补齐的记录数。
            "fallback_dates": fallback_dates,
            # 两个日期均无效的记录仍计入总量，在明细中以空日期单列。
            "unknown_dates": unknown_dates,
            "technical_types": list(TECHNICAL_TYPES),
            "types": list(SUPPORT_TYPES),
            "rows": [
                {"day": day, "type": intent, "status": state, "reason": reason, "count": count}
                for (day, intent, state, reason), count in sorted(
                    counts.items(), key=lambda pair: (pair[0][0] or "", *pair[0][1:])
                )
            ],
        }
