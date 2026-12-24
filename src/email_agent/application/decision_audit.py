"""建立简洁、安全的邮件处理决策记录。"""

# 已转人工的意图中命中这些词时，补记业务或高风险原因。
_BUSINESS_INTENT_TERMS = (
    "business",
    "order",
    "quote",
    "price",
    "refund",
    "return",
    "warranty",
    "业务",
    "订单",
    "报价",
    "价格",
    "退款",
    "退货",
    "保修",
    "投诉",
)
# 决策记录允许保存的处理结果，包括未能确定的状态。
DECISION_ACTIONS = {
    "awaiting_confirmation",
    "auto_sent",
    "draft_ready",
    "escalated",
    "failed",
    "skipped_self",
    "unknown",
}
# 处理模式、情绪和紧急程度仅记录下列枚举值。
_MODES = {"semi_auto", "full_auto", "unknown"}
_SENTIMENTS = {"neutral", "positive", "angry", "negative", "unknown"}
_URGENCIES = {"low", "medium", "high", "unknown"}
# 阻止自动回复的原因代码，同一封邮件可同时命中多项。
BLOCKING_REASONS = {
    "filter_restored",
    "recipient_unverified",
    "self_message",
    "business_or_high_risk",
    "visual_risk",
    "translation_failed",
    "missing_knowledge",
    "reply_generation_failed",
    "reply_review_flagged",  # 规则或复核模型指出了具体风险
    "reply_review_unavailable",  # 无法取得完整的模型复核结果
    "case_assisted",  # 起草时曾参考历史案例，必须人工确认
    "app_confirmation",  # 设备与应用不一致、目标不明或仅有应用名称依据
    "processing_failure",
    "smtp_uncertain",
    "semi_auto_mode",
    "intent_not_auto_allowed",
    "media_processing_error",
    "web_search_auto_send_disabled",
    "attachment_processing_error",
    "product_conflict",
    "unknown",
}
# 记录处理过程中出现的证据和风险特征，供人工复盘。
_SIGNALS = (
    "visual_risk",
    "web_search_fallback",
    "media_present",
    "attachments_present",
    "attachment_text_present",
    "product_context_present",
    "product_conflict",
    "unknown",
)


def _enum(value: str, allowed: set[str], fallback: str = "unknown") -> str:
    """保留允许的分类值，遇到未知文本时返回指定占位值。"""
    text = str(value or "").strip()
    return text if text in allowed else fallback


def _signal(value: str) -> str:
    """将未约定的信号统一归入 unknown，避免记录自由文本。"""
    text = str(value or "").strip()
    return text if text in _SIGNALS else "unknown"


def build_decision_trace(
    *,
    action: str,
    mode: str,
    intent: str,
    sentiment: str,
    urgency: str,
    auto_allowed_intent: bool,
    local_knowledge_hits: int,
    used_web_search: bool,
    media_count: int,
    attachment_count: int,
    known_intents: set[str] | list[str] | tuple[str, ...] | None = None,
    blocking_reasons: list[str] | None = None,
    signals: list[str] | None = None,
) -> dict:
    """按允许的分类值和计数生成决策摘要，补齐并去重阻断原因。"""
    # 只记录约定的分类值，未知内容统一归为 unknown，避免把模型自由文本写入决策记录。
    action = _enum(action, DECISION_ACTIONS)
    mode = _enum(mode, _MODES)
    known_intent_set = set(known_intents or [])
    known_intent_set.add("unknown")
    intent = str(intent or "unknown").strip()
    if intent not in known_intent_set:
        intent = "unknown"
    sentiment = _enum(sentiment, _SENTIMENTS)
    urgency = _enum(urgency, _URGENCIES)
    # 在调用方给出的原因上补全模式和业务限制，输出时按首次出现的顺序去重。
    reasons = list(blocking_reasons or [])
    if action == "draft_ready" and mode == "semi_auto":
        reasons.append("semi_auto_mode")
    if action == "escalated" and (urgency == "high" or sentiment == "angry"):
        reasons.append("business_or_high_risk")
    if action == "escalated" and any(term in intent.lower() for term in _BUSINESS_INTENT_TERMS):
        reasons.append("business_or_high_risk")

    return {
        "action": action,
        "mode": mode,
        "intent": intent,
        "sentiment": sentiment,
        "urgency": urgency,
        "auto_allowed_intent": auto_allowed_intent,
        "local_knowledge_hits": local_knowledge_hits,
        "used_web_search": used_web_search,
        "media_count": media_count,
        "attachment_count": attachment_count,
        "blocking_reasons": list(
            dict.fromkeys(_enum(reason, BLOCKING_REASONS) for reason in reasons)
        ),
        "signals": list(dict.fromkeys(_signal(signal) for signal in (signals or []))),
    }
