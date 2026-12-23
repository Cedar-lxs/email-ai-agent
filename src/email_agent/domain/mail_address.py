"""从原始邮件头提取单一回复目标，投递前再校验纯邮箱地址。"""

import re
from dataclasses import dataclass
from email import policy
from email.errors import MessageError
from email.headerregistry import Address
from email.message import Message


@dataclass(frozen=True)
class ReplyAddress:
    """解析原始邮件头后保留的回复候选地址及人工核对原因。"""

    address: str  # From 中可识别的单一邮箱
    display_name: str  # 发件人的显示名，仅供界面展示
    reply_to: str  # Reply-To 中单独声明的地址
    error: str  # 需要人工核实的原因，非空时禁止直接投递


# 域名的单个标签长度至多 63 个字符，首尾不能为连字符。
_DOMAIN_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
# 将邮件头解析器报告的格式异常统一交给人工核对。
_PARSE_ERRORS = (ValueError, MessageError, IndexError, TypeError, AttributeError, RecursionError)


def validate_recipient(value: str) -> str:
    """投递只接受一个完整的邮箱地址，不从显示名或地址列表中猜测目标。"""
    if not isinstance(value, str) or not value.isascii() or not value.isprintable():
        raise ValueError("收件地址为空或含不支持的字符")
    value = value.strip()
    try:
        mailbox = Address(addr_spec=value)
    except _PARSE_ERRORS as exc:
        raise ValueError("收件地址格式无效，请在原邮箱核对") from exc
    if (
        not mailbox.username
        or mailbox.addr_spec != value
        or len(mailbox.username) > 64
        or len(value) > 254
        or not all(_DOMAIN_LABEL.fullmatch(label) for label in mailbox.domain.split("."))
    ):
        raise ValueError("收件地址格式无效，请在原邮箱核对")
    return value


def _single_mailbox(msg: Message, name: str) -> tuple[Address | None, str]:
    """读取指定邮件头的唯一邮箱，缺少可选的 Reply-To 时允许返回空值。"""
    # raw_items 保留重复的头字段。只读取第一个字段会漏掉其他候选收件人。
    values = [v for key, v in msg.raw_items() if key.lower() == name.lower()]
    if not values:
        return None, "缺少 From 发件地址" if name == "From" else ""
    if len(values) != 1:
        return None, f"存在多个 {name} 邮件头，请人工核对"
    try:
        raw = values[0]
        if not raw.isascii():
            # 兼容旧版 MIME 解析器用 surrogateescape 暂存的 UTF-8 显示名。
            raw = raw.encode("utf-8", "surrogateescape").decode("utf-8")
        header = policy.default.header_fetch_parse(name, raw)
        if (
            header.defects
            or raw.rstrip().endswith(",")
            or len(header.addresses) != 1
            or any(group.display_name is not None for group in header.groups)
        ):
            return None, f"{name} 地址不唯一或格式异常，请人工核对"
        mailbox = header.addresses[0]
        validate_recipient(mailbox.addr_spec)
    except _PARSE_ERRORS:
        return None, f"{name} 地址无法安全解析，请人工核对"
    return mailbox, ""


def parse_reply_address(msg: Message) -> ReplyAddress:
    """保留唯一可识别的 From 和 Reply-To，冲突时交给人工核对。"""
    sender, sender_error = _single_mailbox(msg, "From")
    reply, reply_error = _single_mailbox(msg, "Reply-To")
    error = sender_error or reply_error
    if (
        sender
        and reply
        and (sender.username != reply.username or sender.domain.lower() != reply.domain.lower())
    ):
        error = "Reply-To 与 From 地址不一致，请在原邮箱核对"
    return ReplyAddress(
        address=sender.addr_spec if sender else "",
        display_name=sender.display_name if sender else "",
        reply_to=reply.addr_spec if reply else "",
        error=error,
    )
