"""邮件风险分流规则。业务诉求和危险操作优先于模型给出的技术分类。"""

import re
import unicodedata
from collections.abc import Iterable

from email_agent.domain.models import IntentResult

# ASCII 词边界让“需要refund”可以命中，同时避免把 recorder 当作订单。
# return 和 order 也用于错误码、启动顺序等技术描述，需结合上下文判断。
_BUSINESS = re.compile(
    r"订单|下单|报价|询价|价格|多少钱|发票|物流|发货|退款|退换货|退货|换货|保修|质保|"
    r"投诉|采购|购买|付款|赔偿|商务合作|商业合作|经销商|索赔|理赔|费用|收费|法律|起诉|诉讼|"
    r"\b(?:refunds?|reimbursements?|invoices?|shipping|shipments?|pricing|prices?|quotes?|"
    r"quotations?|warrant(?:y|ies)|complaints?|purchas(?:e[sd]?|ing)|payments?|compensation|"
    r"rma|partnerships?|buy|money back|fees?|legal action|lawsuits?|legal disputes?|how much .{0,40}\bcost)\b|"
    r"\bhow much (?:is|are) (?:the |a |this )?(?:switch|unit|device|[a-z]+-?\d\w*)\b|"
    r"\b(?:my|our|your|this|an|the|place|cancel|track|to) orders?\b(?! of\b)|"
    r"\border\b *(?:#|[a-z]{0,8}-?\d|status\b|number\b|tracking\b|confirmation\b|no\.)|"
    r"\b(?:return|exchange|send back) (?:it|this|these|my|our)\b|"
    r"\b(?:return|exchange) (?:the |a |an )?(?:switch|unit|device|item|product)s?\b|"
    r"\b(?:request|arrange|start|initiate|need|want) a return\b|"
    r"\b(?:return (?:request|policy|label|authorization)|a replacement|send it back)\b",
    re.ASCII | re.IGNORECASE,
)

# 仅提及供电参数、PoE 型号或固件版本不能证明客户要执行危险操作。
_RISKY_OPERATION = re.compile(
    r"恢复出厂|还原出厂|恢复默认|重置|复位|刷机|刷写|升级|降级|回滚|"
    r"更新.{0,10}固件|固件.{0,10}更新|清空|清除|删除|数据丢失|数据恢复|"
    r"断电|拔电源|切断供电|拆机|拆解|开壳|触电|短路|冒烟|烧毁|进水|漏电|安全隐患|"
    r"\b(?:reset(?:s|ting)?|factory[- ](?:defaults?|settings)|restore[- ]defaults?|"
    r"upgrad(?:e[sd]?|ing)|downgrad(?:e[sd]?|ing)|rollback|reflash(?:ing)?|"
    r"disassembl(?:y|e|ing)|delet(?:e|ing)|eras(?:e|ing)|wipe|data loss|data recovery|"
    r"electric shock|short circuit|smoke|burning|water damage|safety hazard)\b|"
    r"\b(?:firmware|software|fw)\b.{0,35}\b(?:updates?|flashing|installation)\b|"
    r"\b(?:updat(?:e|ing)|flash|install|roll back)\b.{0,35}\b(?:firmware|software|fw)\b|"
    r"\b(?:power[- ](?:off|cycl(?:e|ing))|(?:cut|disconnect|remove|turn off) (?:the )?power|"
    r"unplug|open (?:the )?(?:case|casing|enclosure))\b",
    re.ASCII | re.IGNORECASE,
)


def requires_manual_review(text: str) -> bool:
    """检查完整主题和正文，兼容全角字符及换行分隔的操作描述。"""
    normalized = " ".join(unicodedata.normalize("NFKC", text).split())
    return bool(_BUSINESS.search(normalized) or _RISKY_OPERATION.search(normalized))


def reply_requires_manual_review(
    intent: IntentResult, *texts: str, attachment_texts: Iterable[str] = ()
) -> bool:
    """低风险技术类可继续检索和起草，模型要求人工确认时仍须阻止自动发送。"""
    # 缺少风险级别时允许生成草稿，但不把未识别的情绪和紧急程度当成低风险。
    if (
        intent.needs_human is not False
        or intent.sentiment not in ("positive", "neutral", "negative")
        or intent.urgency not in ("low", "medium")
        or any(requires_manual_review(text) for text in texts if text)
    ):
        return True
    # 模型只能看到限定长度的上下文。另逐份筛查已提取的文本，避免后面的附件被遮住。
    return any(requires_manual_review(text) for text in attachment_texts if text)
