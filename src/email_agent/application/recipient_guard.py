"""将审核和重发目标与受信任的本地原件核对，拒绝沿用误解析的历史地址。"""

import hashlib
from email.errors import MessageError
from email.parser import BytesHeaderParser

from email_agent.domain.mail_address import parse_reply_address, validate_recipient


def verified_original(store, message_id: str) -> bytes:
    """只允许读取当前邮箱暂存目录内、已登记且摘要一致的原件。"""
    if store is None or store.spool is None:
        raise ValueError("未关联原始邮件，请在原邮箱核对")
    jobs = store.find_jobs_by_message_id(message_id)
    sources = [j for j in jobs if j["raw_path"]]
    if not sources:
        raise ValueError("原始邮件不可用，请回到原邮箱核对并回复")
    if any(j["account"] != store.account or j["folder"] != "INBOX" for j in sources):
        raise ValueError("原始邮件所属邮箱或文件夹不一致")
    if len({j["raw_sha256"] for j in sources}) != 1:
        raise ValueError("同一邮件标识对应多个不同原件，请在原邮箱核对")
    source = sources[-1]
    try:
        raw = store.spool.read(source["raw_path"])
    except (OSError, ValueError) as exc:
        raise ValueError("原始邮件无法读取，请在原邮箱核对") from exc
    if hashlib.sha256(raw).hexdigest() != source["raw_sha256"]:
        raise ValueError("原始邮件校验失败，已停止投递")
    return raw


def recipient_details(store, message_id: str, sender: str) -> dict:
    """核对存档地址与原件，返回收件人、回复地址及审核时应展示的警告。"""
    info = {
        # 核验得到的收件地址，仅在没有地址警告时方可用于投递。
        "resolved_recipient": "",
        # 原始邮件头声明的回复地址，供审核人对照。
        "reply_to": "",
        # 核验未通过的具体原因，非空时必须阻止发信。
        "address_warning": "",
        # 经完整性校验的原件能否下载，与地址是否有效分开记录。
        "original_available": False,
    }
    try:
        # 仅使用本地原件。解析失败时仍允许客服下载完整邮件以便核对。
        if store is not None and store.spool is not None:
            raw = verified_original(store, message_id)
            info["original_available"] = True
            try:
                header = BytesHeaderParser().parsebytes(raw)
                original_id = str(header.get("Message-ID", "")).strip().strip("<>")
            except (MessageError, ValueError, TypeError, RecursionError) as exc:
                raise ValueError("原始邮件头无法解析，请在原邮箱核对") from exc
            if not original_id:
                original_id = f"generated-{hashlib.sha256(raw).hexdigest()[:32]}@local"
            if original_id != message_id:
                raise ValueError("原始邮件标识与工单不一致，已停止投递")
            address = parse_reply_address(header)
            info.update(resolved_recipient=address.address, reply_to=address.reply_to)
            if address.error:
                raise ValueError(address.error)
            if sender != address.address:
                raise ValueError("保存的收件地址与原始邮件不一致，请在原邮箱核对并回复")
        info["resolved_recipient"] = validate_recipient(sender)
    except ValueError as exc:
        info["address_warning"] = str(exc)
    return info


def validate_review_recipient(db, store, message_id: str) -> str:
    """返回审核通过的收件地址，缺少原邮件记录或核验失败时抛出异常。"""
    row = db.get_email(message_id)
    if not row:
        raise ValueError("找不到邮件")
    details = recipient_details(store, message_id, row["sender"])
    if details["address_warning"]:
        raise ValueError(details["address_warning"])
    return details["resolved_recipient"]
