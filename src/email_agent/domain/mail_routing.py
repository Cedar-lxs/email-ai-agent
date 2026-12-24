"""邮件风险分流规则。业务诉求和危险操作优先于模型给出的技术分类。"""

import re
import unicodedata
from collections.abc import Iterable

from email_agent.domain.models import IntentResult

# ASCII 词边界让“需要refund”可以命中，同时避免把 recorder 当作订单。
# return 和 order 也用于错误码、启动顺序等技术描述，需结合上下文判断。
_BUSINESS = re.compile(
    r"订单|下单|报价|询价|价格|多少钱|发票|开票|物流|发货|收货地址|(?:无法|尚未)收货|"
    r"退款|退换货|退货|换货|保修|质保|"
    r"投诉|采购|购买|订购|买了|想买|要买|再买|付款|赔偿|商务合作|商业合作|经销商|"
    r"索赔|理赔|费用|收费|法律|起诉|诉讼|"
    r"\b(?:refunds?|reimbursements?|invoices?|shipping|shipments?|pricing|prices?|quotes?|"
    r"quotations?|warrant(?:y|ies)|complaints?|purchas(?:e[sd]?|ing)|payments?|compensation|"
    r"rma|partnerships?|buy(?:ing)?|bought|money back|fees?|legal action|lawsuits?|legal disputes?|"
    r"how much .{0,40}\bcost|no delivery|delivery (?:status|date|time))\b|"
    r"\b(?:send|order|need|want|get) (?:me |us )?(?:(?:one|\d+) )?(?:another|more|additional) "
    r"(?:\d+ )?(?:units?|devices?|switch(?:es)?|pieces?|pcs)\b|"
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

# 上传、安装也常用于截图、日志等售后资料。只在同一短语中匹配固件操作，
# 保留型号和版本号中的小数点，避免把“请上传截图，查看固件版本”拼成一次刷写。
_FILE_ACTION = (
    r"(?:上传|上载|导入|(?<!已)安装(?!的固件版本)|刷入|烧录|写入|"
    r"\b(?:upload(?:s|ed|ing)?|install(?:s|ing)?|flash(?:ed|ing)?)\b)"
)
_FIRMWARE_FILE = (
    r"(?:固件(?!(?:版本号?|页面)?的?(?:截图|照片|图片|说明|日志))|镜像|"
    r"\b(?:firmware|fw)\b(?! (?:version )?(?:screenshot|photo|log|manual|release notes))|"
    r"\.(?:bin|img)\b(?!\.[a-z]))(?!\.(?:png|jpe?g|gif|pdf|txt|log)\b)"
)
_FILE_CONTEXT = (
    r"(?:(?![。！？；，!?,;]|\.\s|截图|图片|照片|日志|查看|检查|"
    r"\b(?:screenshots?|images? (?:of|showing|with)|photos?|pictures?|logs?|check|verify)\b).){0,48}"
)
_FIRMWARE_OPERATION = re.compile(
    rf"{_FILE_ACTION}{_FILE_CONTEXT}{_FIRMWARE_FILE}|"
    # image 也指普通图片，单独出现时只与 flash 类操作连用。
    rf"\bflash(?:ed|ing)?\b{_FILE_CONTEXT}\bimage\b|"
    rf"{_FIRMWARE_FILE}(?: ?(?:文件|包|镜像)| (?:file|package|image))? *"
    rf"(?:(?:and |then )?(?:click|select) |并点击|进行)?{_FILE_ACTION}",
    re.ASCII | re.IGNORECASE,
)


# 常见回复引导行。仅匹配完整的一行，避免正文里提及“历史邮件”时截断后续问题。
_REPLY_BOUNDARY = re.compile(
    r"(?:-{2,}\s*(?:original message|forwarded message|原始邮件|转发邮件)\s*-{2,}|"
    r"on .{1,500} wrote[:：]|在.{1,500}写道[:：])",
    re.IGNORECASE,
)
# Outlook 引用的起始行。还要核对下方的配套邮件头，防止误截网络配置中的 From:。
_FROM_HEADER = re.compile(r"(?:from|发件人)\s*[:：]", re.IGNORECASE)
# 引用原信的发送时间或主题，用于确认上方的发件人行是否为历史邮件边界。
_DETAIL_HEADER = re.compile(r"(?:sent|date|subject|发送时间|日期|主题)\s*[:：]", re.IGNORECASE)

# 仅在当前来信有配置、使用或具体故障线索时，才允许把已购经历当作背景。
_TECHNICAL_REQUEST = re.compile(
    r"配置|安装|设置|故障|掉线|断网|断连|离线|不通电|不供电|不亮|不工作|"
    r"(?:无法|不能)(?:连接|启动|上网|登录|供电|访问|使用)|是否支持|端口镜像|"
    r"如何使用|怎么使用|怎样使用|网络不通|丢包|卡顿|"
    r"(?:如何|怎么|怎样)(?:进入|访问|登录)(?:交换机的?)?(?:管理|后台|网页)|"
    r"\bhow (?:do i|can i|to) (?:access|log in|sign in)\b|"
    r"\b(?:configur(?:e|ing|ation)|set ?up|install(?:ing|ation)?|how (?:do i|to) use|"
    r"offline|disconnect(?:s|ed|ing)?|no (?:link|power|internet|connection)|"
    r"port mirroring|does (?:it|this|the switch) support|can i use|"
    r"(?:not|stopped) working|(?:cannot|can['’]t|doesn['’]t|does not|won['’]t|unable to) "
    r"(?:work|connect|access|log in|power on|turn on)|packet loss|troubleshoot(?:ing)?)\b",
    re.ASCII | re.IGNORECASE,
)
# 只消去已经完成的购买动作，后续同一句里的采购、退款、保修等诉求仍须逐项检查。
_PAST_PURCHASE = re.compile(
    r"(?:已(?:经)?|之前|此前|曾经|最近|刚刚|刚)(?:购买|采购|买)(?:了|的)?|"
    r"(?:购买|采购|买)(?:了|的)|"
    r"\b(?:i|we)(?:['’]ve)? (?:have |already |recently |just |had |previously )*"
    r"(?:purchased|bought)\b",
    re.ASCII | re.IGNORECASE,
)
# 假设购买或询问再次采购时，不按已购背景放行。
_PURCHASE_CONDITION = re.compile(
    r"(?:如果|假如|是否|能否|准备|计划|考虑|希望|想|打算)(?:我们?)?(?:购买|采购|买)|"
    r"\b(?:if|suppose|assuming) (?:i|we) (?:had |already )*(?:purchased|bought)\b",
    re.ASCII | re.IGNORECASE,
)


def current_request_body(body: str) -> str:
    """提取本次来信，保留逐行引用之间的回复；只剩引用时回退到原文避免丢失诉求。"""
    lines = body.splitlines()  # 保留换行边界，用于识别独立引用行和邮件头。
    current = []  # 客户本轮未被引用标记包裹的行。
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(">"):
            continue
        if _REPLY_BOUNDARY.fullmatch(stripped):
            # Gmail 等客户端使用 > 包围旧文时，下方仍可能有客户逐段填写的回答。
            if any(tail.lstrip().startswith(">") for tail in lines[index + 1 : index + 3]):
                continue
            break
        if _FROM_HEADER.match(stripped) and any(
            _DETAIL_HEADER.match(tail.strip()) for tail in lines[index + 1 : index + 5]
        ):
            break
        current.append(line)
    return "\n".join(current).strip() or body


def requires_direct_handoff(text: str) -> bool:
    """决定是否在检索前转人工。已购背景或历史引用仅可放行起草，投递仍检查完整原件。"""
    if not requires_manual_review(text):
        return False
    # 先分离本轮问题再合并空白；业务词或危险操作可能跨行，必须在去除背景后复查。
    current = " ".join(unicodedata.normalize("NFKC", current_request_body(text)).split())
    # 当本次没有风险词，且全文唯一信号是旧引文中的已购经历，交给本轮意图判断。
    # 只说“此前购买过”而未描述问题、含报价或高风险操作的邮件仍需人工确认。
    if not requires_manual_review(current):
        original = " ".join(unicodedata.normalize("NFKC", text).split())
        if not requires_manual_review(_PAST_PURCHASE.sub(" ", original)):
            return False
    if not _TECHNICAL_REQUEST.search(current) or _PURCHASE_CONDITION.search(current):
        return True
    return requires_manual_review(_PAST_PURCHASE.sub(" ", current))


def requires_manual_review(text: str) -> bool:
    """检查完整主题和正文，兼容全角字符及换行分隔的操作描述。"""
    return bool(reply_risk_types(text))


def reply_risk_types(text: str) -> list[str]:
    """区分商业承诺与危险操作，供审核页分别提示，沿用收件时的同一套规则。"""
    normalized = " ".join(unicodedata.normalize("NFKC", text).split())
    risks = []
    if _BUSINESS.search(normalized):
        risks.append("commercial")
    if _RISKY_OPERATION.search(normalized) or _FIRMWARE_OPERATION.search(normalized):
        risks.append("safety")
    return risks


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
