"""在调用检索和生成服务前识别平台通知及明确的营销邮件。"""

import re
import unicodedata
from email.utils import getaddresses
from html import unescape

from email_agent.domain.mail_address import validate_recipient

# 以地址的实际域名为准，不能依据显示名、正文中的 Facebook 链接或相似后缀排除。
_FACEBOOK_DOMAINS = ("facebookmail.com", "facebook.com", "fb.com")
_REPLY = re.compile(r"^(?:re|fw|fwd|回复|答复|转发|回覆|答覆|轉發|轉寄)\s*:", re.ASCII)
_QUOTED = re.compile(
    r"^[ \t]*(?:>|-{2,} *(?:original message|forwarded message|原始邮件)|"
    r"(?:from|发件人)\s*[:：]|on [^\n]{1,180}wrote:|在[^\n]{1,160}写道[:：])|"
    r"<blockquote\b|<div[^>]{0,150}\bgmail_quote\b",
    re.MULTILINE | re.ASCII,
)

# 展会名称、展位、广告等词也会出现在客户说明故障的上下文中，不能单独命中。
_TRADITIONAL = str.maketrans(
    "會場覽設計臺運輸參觀邀請誠臨蒞務聯繫銷廣優購斷線網離無報維機訂裝貨關專",
    "会场览设计台运输参观邀请诚临莅务联系销广优购断线网离无报维机订装货关专",
)
_EVENT = re.compile(
    r"展会|展场|展览|博览会|交易会|广交会|展台|展位|展商|参展|观展|电子展|行业展|技术展|"
    r"\b(?:expo|exhibitions?|exhibitors?|trade[ -]?(?:show|fair)|canton fair|booths?|"
    r"conferences?|ces|computex|gitex)\b",
    re.ASCII,
)
_INVITATION = re.compile(
    r"邀[请约]|诚邀|特邀|恭候|莅临|报名|(?:欢迎|快来)参观|预登记|预订展位|展位预订|招展|招商|"
    r"\b(?:invite[ds]?|invitation|visit (?:us|our)|meet us|join us|see you at|"
    r"exhibiting at|come (?:and )?visit|hall [a-z0-9-]+[, ]+booth|"
    r"register (?:now|today|for free)|reserve your|book (?:your|a) booth|early bird)\b",
    re.ASCII,
)
# AD 也可能指 Active Directory，仅在有括号或冒号的明确标签中识别该缩写。
_AD_TAG = re.compile(
    r"^[\[【(]?(?:(?:广告|推广|advertisement|sponsored)(?:[\]】): ]|$)|ad[\]】):])"
)
_PROMOTION = re.compile(
    r"展(?:台|位|览|厅|场)(?:设计|搭建|搭设|布置|装修|租赁|招租|服务)|"
    r"(?:参展商|展商|参会者)(?:名录|名单|数据)|展会招商|"
    r"限时优惠|专属优惠|优惠券|促销|大促|特惠|限时抢购|立即抢购|折扣码|"
    r"\b(?:booth (?:design|construction|rental)|(?:exhibitor|attendee)s? (?:list|database)|"
    r"(?:exclusive|special|limited[ -]time|promotional) (?:offer|deal|discount)s?|"
    r"(?:flash|black friday|clearance) sale|"
    r"(?:promo|coupon|discount) code|shop now|buy one get one|\d{1,3}% off)\b|"
    r"\bsave (?:up to )?\d{1,3}%",
    re.ASCII,
)
_EVENT_SERVICES = re.compile(
    r"展运服务|展设.{0,25}搭建|展(?:场|台|位).{0,40}装潢|(?:展品|展览)(?:运输|物流)服务|"
    r"(?:承接|专业|提供).{0,12}(?:展运|展品运输|展台搭建)"
)

# 退订链接及群发邮件头也见于正常通知。必须同时存在独立的推广内容。
_UNSUBSCRIBE = ("unsubscribe", "退订", "退訂")
_CAMPAIGN = re.compile(
    r"新品发布|招商加盟|产品推广|厂家直销|外贸获客|"
    r"\b(?:newsletter|product launch|new arrivals?|factory direct|speciali[sz]e in|"
    r"export(?:ing)? (?:worldwide|business|services|offers?)|global sales export|"
    r"global\b.{0,60}\bexport(?:ing)?\b.{0,60}\bsales|global selling\b.{0,60}\bsuppliers?|"
    r"we supply|leading (?:supplier|manufacturer))\b",
    re.ASCII,
)
# 优先保留客户的故障说明。常见广告页眉“无法显示邮件”自身不属于设备故障。
_SUPPORT = re.compile(
    r"故障|掉线|断网|断连|离线|不通电|不亮|求助|报修|退换货|"
    r"(?:如何|怎么|怎样|无法|不能)(?:设置|配置|安装|连接|使用|供电|上网|启动|开机|登录|访问|绑定)|"
    r"\b(?:offline|outage|no (?:link|power|internet)|not working|"
    r"(?:can['’]t|cannot|won['’]t|doesn['’]t|will not|how (?:do i|can i|to)) "
    r"(?:work|connect|turn on|power on|configure|install|log in|access|set up|reset)|"
    r"disconnected|troubleshoot(?:ing)?|packet loss|rma|network (?:issue|problem))\b",
    re.ASCII,
)


def _from_facebook(sender: str) -> bool:
    """支持历史记录中的显示名格式。地址不唯一时交回原有的地址校验流程。"""
    if len(sender) > 1024 or not any(domain in sender for domain in _FACEBOOK_DOMAINS):
        return False
    try:
        addresses = getaddresses([sender])
        if len(addresses) != 1:
            return False
        mailbox = validate_recipient(addresses[0][1])
    except (ValueError, RecursionError):
        return False
    host = mailbox.rsplit("@", 1)[1]
    return any(host == domain or host.endswith("." + domain) for domain in _FACEBOOK_DOMAINS)


def _exhibition_pitch(text: str) -> bool:
    """展品运输也可能是客户咨询，交叉确认展商、货运代理及揽客线索。"""
    if _INVITATION.search(text) or _EVENT_SERVICES.search(text):
        return True
    return (
        any(term in text for term in ("展商", "展品", "展运"))
        and any(term in text for term in ("货运", "运输", "物流"))
        and any(term in text for term in ("代理", "报关"))
        and any(term in text for term in ("专业", "服务", "合作", "联系"))
    )


def normalize_keyword(value: str) -> str:
    """统一全半角、字母大小写和多余空白，关键词仅作字面匹配。"""
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def custom_keyword_matches(subject: str, body: str, keywords: list[str]) -> bool:
    """只检索本次主题和正文开头，跳过沿用的旧标题及转发、引用区。"""
    title = normalize_keyword((subject or "")[:512])
    if _REPLY.match(title):
        title = ""
    current = _QUOTED.split((body or "")[:2048].casefold(), maxsplit=1)[0]
    excerpt = normalize_keyword(current)
    return any(term in title or term in excerpt for term in keywords)


def exclusion_reason(sender: str, subject: str, body: str = "", *, bulk: bool = False) -> str:
    """返回可审计的排除原因，无法确认时保留来信。"""
    if _from_facebook((sender or "").lower()):
        return "facebook"

    # 只分析当前来信开头。回复沿用的旧标题和引用区常含上次活动的宣传文案。
    title = unicodedata.normalize("NFKC", (subject or "")[:512]).strip().casefold()
    if _REPLY.match(title):
        title = ""
    body = body or ""
    parts = _QUOTED.split(body[:2048].casefold(), maxsplit=1)
    excerpt = parts[0]
    if "<" in excerpt or "&" in excerpt:
        excerpt = unescape(re.sub(r"<[^>]{1,300}>", " ", excerpt))
    # 长文只补查页尾的退订信号，识别到引用分隔符后不再读取原信的退订信息。
    mailing = bulk or any(term in excerpt for term in _UNSUBSCRIBE)
    if not mailing and len(parts) == 1 and len(body) > 2048:
        footer = body[-1024:].casefold()
        if any(term in footer for term in _UNSUBSCRIBE):
            footer = _QUOTED.split(footer, maxsplit=1)[0]
            mailing = any(term in footer for term in _UNSUBSCRIBE)
    text = " ".join((title + " " + unicodedata.normalize("NFKC", excerpt[:768])).split())
    if not text.isascii():
        text = text.translate(_TRADITIONAL)
    promotional = (
        _AD_TAG.match(text)
        or _PROMOTION.search(text)
        or (_EVENT.search(text) and _exhibition_pitch(text))
        or (mailing and _CAMPAIGN.search(text))
    )
    if promotional and not _SUPPORT.search(text):
        return "promotion"
    return ""
