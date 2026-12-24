"""区分注册邮件未送达与设备绑定、重复登录、密码重置。"""

import re

from email_agent.domain.mail_routing import requires_manual_review
from email_agent.domain.product_apps import AppContext

# 注册或新账号是必要条件，仅询问登录验证码不能触发注册核查。
_REGISTRATION = re.compile(
    r"注册|新账号|新账户|激活(?:账号|账户)|\b(?:regist(?:er|ering|ration)|sign[ -]?up|new account|account activation)\b",
    re.I | re.ASCII,
)
# 必须同时有验证邮件、验证码或激活邮件的明确描述。
_CODE = re.compile(
    r"验证码|验证邮件|激活邮件|注册邮件|(?:verification|activation|confirmation|registration|captcha|security)"
    r"(?:/captcha)?[ -]+(?:code|e-?mail)|e-?mail (?:code|verification)",
    re.I,
)
# 排除只讲“验证码登录”的条目。中英文均允许缺失现象在消息名称之前或之后。
_MISSING = re.compile(
    r"收不到|未收到|没(?:有)?收到|未送达|无法收到|未到达|发不出|未到邮箱|未能收到|"
    r"\b(?:no (?:verification |activation |registration |confirmation |security )?(?:code|e-?mail)|"
    r"missing|undelivered|never (?:arriv\w*|receiv\w*|get\w*|got|came)|"
    r"(?:not|cannot|can't|[a-z]+n't) (?:being )?(?:arriv\w*|receiv\w*|get\w*|coming|delivered|come|sent))\b",
    re.I | re.ASCII,
)


def concerns_registration_delivery(text: str) -> bool:
    """仅接受同时指向注册、验证邮件和未送达现象的来信或知识片段。"""
    compact = " ".join(text.split()).replace("’", "'")
    return bool(
        _REGISTRATION.search(compact) and _CODE.search(compact) and _MISSING.search(compact)
    )


def manual_delivery_inquiry(app: AppContext, text: str) -> str:
    """只供客服主动起草时询问投递时间，不能确认服务器状态、激活账号或索要验证凭据。"""
    if (
        not app.mentioned
        or app.needs_confirmation
        or requires_manual_review(text)
        or not concerns_registration_delivery(text)
    ):
        return ""
    return (
        f"I'm sorry the verification email for your {app.target} registration hasn't arrived.\n\n"
        "To help us check delivery, could you share the date, approximate time and time zone "
        "of your most recent request? Please do not send your password or verification code.\n\n"
        "We cannot confirm delivery or account activation from the information available.\n\n"
        "Technical Support"
    )
