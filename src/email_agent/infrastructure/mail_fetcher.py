"""
IMAP 模块：连接阿里企业邮箱，拉取未读邮件并解析
"""

import asyncio
import base64
import email
import hashlib
import imaplib
import re
from datetime import date, timezone
from email.header import decode_header
from email.parser import BytesHeaderParser
from email.utils import parsedate_to_datetime

from email_agent.domain.mail_address import parse_reply_address
from email_agent.domain.models import EmailAttachment, EmailMedia, ParsedEmail


class MailFetcher:
    """阿里企业邮箱 IMAP 客户端"""

    SUPPORTED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
    SUPPORTED_VIDEO_TYPES = {"video/mp4", "video/quicktime", "video/webm", "video/x-msvideo"}
    MEDIA_EXTENSIONS = {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "video/mp4": ".mp4",
        "video/quicktime": ".mov",
        "video/webm": ".webm",
        "video/x-msvideo": ".avi",
    }

    def __init__(self, server: str, port: int, account: str, password: str, timeout: float = 30):
        self.server = server
        self.port = port
        self.account = account
        self.password = password
        self.timeout = max(5.0, float(timeout))
        self._conn = None

    def connect(self):
        """建立 SSL 连接并登录"""
        self._conn = imaplib.IMAP4_SSL(self.server, self.port, timeout=self.timeout)
        self._conn.login(self.account, self.password)

    async def connect_async(self):
        """在线程池中建立 IMAP 连接，避免阻塞事件循环。"""
        await asyncio.to_thread(self.connect)

    def disconnect(self):
        if self._conn:
            try:
                self._conn.logout()
            except Exception:
                pass
            finally:
                self._conn = None

    async def disconnect_async(self):
        await asyncio.to_thread(self.disconnect)

    def select_folder(self, folder: str = "INBOX") -> str:
        """Select a folder and return its stable UIDVALIDITY value."""
        status, _ = self._conn.select(folder)
        if status != "OK":
            raise RuntimeError(f"无法选择邮箱文件夹: {folder}")
        _, values = self._conn.response("UIDVALIDITY")
        value = values[0].decode("ascii") if values and values[0] else ""
        if not value.isdigit():
            raise RuntimeError("IMAP 未返回有效 UIDVALIDITY")
        return value

    def search_uids(self, after_uid: int, since_date: date | None = None) -> list[int]:
        criteria = f"UID {max(1, int(after_uid) + 1)}:*"
        if since_date is not None:
            criteria = f"({criteria} SINCE {self._format_imap_date(since_date)})"
        status, data = self._conn.uid("SEARCH", None, criteria)
        if status != "OK":
            raise RuntimeError("IMAP UID 搜索失败")
        try:
            return sorted(int(value) for value in (data[0] or b"").split())
        except (TypeError, ValueError, IndexError) as exc:
            raise RuntimeError("IMAP UID 搜索结果无效") from exc

    def fetch_uid(self, uid: int) -> bytes:
        """保留只需要原文字节的调用方式。"""
        return self.fetch_uid_with_date(uid)[0]

    def fetch_uid_with_date(self, uid: int) -> tuple[bytes, str]:
        # 使用 PEEK 拉取原文，避免下载时就被标为已读。后续由任务流程单独同步已读状态。
        try:
            status, data = self._conn.uid("FETCH", str(int(uid)), "(INTERNALDATE BODY.PEEK[])")
        except imaplib.IMAP4.error as exc:
            # 少数服务器拒绝组合属性。仅在命令格式被拒绝时回退，断线仍由队列补拉。
            if isinstance(exc, imaplib.IMAP4.abort) or "BAD" not in str(exc).upper():
                raise
            status, data = self._conn.uid("FETCH", str(int(uid)), "(BODY.PEEK[])")
        if status != "OK" or not data or not isinstance(data[0], tuple):
            raise RuntimeError(f"IMAP UID {uid} 拉取失败")
        raw = data[0][1]
        if not isinstance(raw, bytes):
            raise RuntimeError(f"IMAP UID {uid} 邮件内容无效")
        return raw, self._internal_date(data)

    @staticmethod
    def _local_time(value: str) -> str:
        """先按原时区解析，再转为与本机任务时钟一致的本地时间。"""
        try:
            parsed = parsedate_to_datetime(value)
            # 邮件头中的 -0000 表示 UTC 时刻，标准库解析后不保留该时区。
            if parsed.tzinfo is None and re.search(r"\s-0000(?:\s|$)", value):
                parsed = parsed.replace(tzinfo=timezone.utc)
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone()
            return parsed.strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError, OSError, OverflowError, IndexError):
            return ""

    @classmethod
    def _internal_date(cls, data) -> str:
        # 服务端可在正文前或后返回属性。只解析协议元数据，不从客户正文中读取日期。
        fields = [data[0][0]]
        if len(data) > 1 and isinstance(data[1], bytes):
            fields.append(data[1])
        metadata = b" ".join(value for value in fields if isinstance(value, bytes))
        match = re.search(rb'\bINTERNALDATE\s+"([^"]+)"', metadata, re.IGNORECASE)
        if not match:
            return ""
        return cls._local_time(match.group(1).decode("ascii", errors="replace"))

    def mark_uid_seen(self, uid: int):
        try:
            status, _ = self._conn.uid("STORE", str(int(uid)), "+FLAGS", "\\Seen")
        except imaplib.IMAP4.error as exc:
            if isinstance(exc, imaplib.IMAP4.abort) or "BAD" not in str(exc).upper():
                raise
            # 仅在服务端拒绝原命令格式后尝试带括号的标记列表，仍然只追加已读标记。
            status, _ = self._conn.uid("STORE", str(int(uid)), "+FLAGS.SILENT", r"(\Seen)")
        if status != "OK":
            raise RuntimeError(f"IMAP UID {uid} 标记已读失败")

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *args):
        self.disconnect()

    def fetch_unread(self) -> list[ParsedEmail]:
        """拉取所有未读邮件"""
        self._conn.select("INBOX")
        # IMAP 搜索：UNSEEN = 未读
        status, data = self._conn.search(None, "UNSEEN")

        if status != "OK" or not data[0]:
            return []

        email_ids = data[0].split()
        emails = []

        for eid in email_ids:
            status, msg_data = self._conn.fetch(eid, "(INTERNALDATE BODY.PEEK[])")
            if status != "OK":
                continue

            raw_email = msg_data[0][1]
            parsed = self._parse_raw_email(raw_email)
            if parsed:
                parsed.received_at = self._internal_date(msg_data) or parsed.received_at
                parsed.imap_uid = eid.decode("ascii", errors="ignore")
                emails.append(parsed)

        return emails

    async def fetch_unread_async(self) -> list[ParsedEmail]:
        """异步拉取未读邮件，不阻塞事件循环。"""
        return await asyncio.to_thread(self.fetch_unread)

    def mark_seen(self, imap_uid: str):
        """仅在邮件成功落库、生成草稿或完成转人工后标记已读。"""
        if self._conn and imap_uid:
            self._conn.store(imap_uid.encode("ascii"), "+FLAGS", "\\Seen")

    async def mark_seen_async(self, imap_uid: str):
        await asyncio.to_thread(self.mark_seen, imap_uid)

    def _parse_raw_email(self, raw_bytes: bytes) -> ParsedEmail:
        """解析原始邮件字节流"""
        msg = email.message_from_bytes(raw_bytes)

        # --- 主题 ---
        subject = self._decode_mime_str(msg.get("Subject", "(无主题)"))

        address = parse_reply_address(msg)

        # --- Message-ID ---
        message_id = str(msg.get("Message-ID", "")).strip().strip("<>")
        if not message_id:
            # 缺少 Message-ID 时使用原始字节的摘要，保证重复解析同一封邮件得到相同标识。
            digest = hashlib.sha256(raw_bytes).hexdigest()[:32]
            message_id = f"generated-{digest}@local"

        # 旧任务可能只有原文，缺少服务器记录的收件时间时才使用 Date。
        received_at = self._local_time(str(msg.get("Date", "")))

        # --- References / In-Reply-To ---
        parents = msg.get_all("In-Reply-To", [])
        if parents:
            parent = str(parents[0]).strip() if len(parents) == 1 else ""
            in_reply_to = parent.strip("<>") if re.fullmatch(r"<[^<>\s]+>|[^<>\s]+", parent) else ""
        else:
            references = re.findall(r"<([^<>\s]+)>", str(msg.get("References", "")))
            in_reply_to = references[-1] if references else ""

        # --- 正文 ---
        body_text = ""
        body_html = ""
        media_items = []
        attachment_items = []

        if msg.is_multipart():
            for part in msg.walk():
                content_type = part.get_content_type()

                charset = part.get_content_charset() or "utf-8"
                payload = part.get_payload(decode=True)

                if payload is None:
                    continue

                # 先分离媒体和附件，再识别正文，避免把文本附件当成客户来信。
                if payload:
                    extracted = self._media_from_part(part, payload, len(media_items) + 1)
                    if extracted:
                        media_items.append(extracted)
                        continue

                attachment = self._attachment_from_part(part, payload)
                if attachment:
                    attachment_items.append(attachment)
                    continue

                try:
                    decoded = payload.decode(charset, errors="replace")
                except (LookupError, UnicodeDecodeError):
                    decoded = payload.decode("utf-8", errors="replace")

                if content_type == "text/plain" and not body_text:
                    body_text = decoded
                elif content_type == "text/html" and not body_html:
                    body_html = decoded
        else:
            charset = msg.get_content_charset() or "utf-8"
            payload = msg.get_payload(decode=True)
            if payload:
                decoded = payload.decode(charset, errors="replace")
                if msg.get_content_type() == "text/html":
                    body_html = decoded
                else:
                    body_text = decoded

        # 如果没有纯文本，从 HTML 中提取
        if not body_text and body_html:
            body_text = self._strip_html(body_html)

        media_items.extend(self._media_from_html_data_urls(body_html, len(media_items) + 1))

        return ParsedEmail(
            message_id=message_id,
            subject=subject,
            sender=address.address,
            sender_name=address.display_name,
            reply_to=address.reply_to,
            address_error=address.error,
            body_text=body_text.strip(),
            body_html=body_html,
            received_at=received_at,
            in_reply_to=in_reply_to,
            media=media_items,
            attachments=attachment_items,
        )

    def parse_raw_email(self, raw_bytes: bytes) -> ParsedEmail:
        """Public MIME parser used by the durable local job worker."""
        return self._parse_raw_email(raw_bytes)

    @staticmethod
    def extract_message_id(raw_bytes: bytes, raw_sha256: str = "") -> str:
        # 入队阶段只取头部。正文或嵌套附件损坏时由独立的处理任务负责重试。
        msg = BytesHeaderParser().parsebytes(raw_bytes)
        message_id = str(msg.get("Message-ID", "")).strip().strip("<>")
        if message_id:
            return message_id
        digest = (raw_sha256 or hashlib.sha256(raw_bytes).hexdigest())[:32]
        return f"generated-{digest}@local"

    @staticmethod
    def _format_imap_date(value: date) -> str:
        # IMAP 日期使用英文月份缩写，显式映射可避免依赖操作系统语言。
        months = (
            "Jan",
            "Feb",
            "Mar",
            "Apr",
            "May",
            "Jun",
            "Jul",
            "Aug",
            "Sep",
            "Oct",
            "Nov",
            "Dec",
        )
        return f"{value.day:02d}-{months[value.month - 1]}-{value.year:04d}"

    # ============================================================
    # 工具方法
    # ============================================================

    def _decode_mime_str(self, raw: str) -> str:
        """解码 MIME 编码的字符串（如 =?UTF-8?B?xxx?=）"""
        parts = decode_header(raw)
        result = []
        for text, charset in parts:
            if isinstance(text, bytes):
                result.append(text.decode(charset or "utf-8", errors="replace"))
            else:
                result.append(text)
        return "".join(result)

    def _media_from_part(self, part, payload: bytes, index: int) -> EmailMedia | None:
        content_type = part.get_content_type().lower()
        if content_type not in self.SUPPORTED_IMAGE_TYPES | self.SUPPORTED_VIDEO_TYPES:
            return None
        disposition = str(part.get("Content-Disposition", "")).lower()
        content_id = str(part.get("Content-ID", "")).strip("<> \t\r\n")
        if content_id and content_type in self.SUPPORTED_IMAGE_TYPES:
            source = "inline_cid"
        elif "attachment" in disposition or part.get_filename():
            source = "attachment"
        elif content_id:
            source = "inline_cid"
        else:
            source = "inline"
        filename = self._decode_filename(part.get_filename())
        if not filename:
            extension = self.MEDIA_EXTENSIONS.get(content_type, ".bin")
            prefix = "inline" if source.startswith("inline") else "media"
            suffix = content_id or str(index)
            filename = f"{prefix}-{suffix}{extension}"
        return self._build_media(filename, content_type, source, content_id, payload)

    def _attachment_from_part(self, part, payload: bytes) -> EmailAttachment | None:
        disposition = str(part.get("Content-Disposition", "")).lower()
        filename = self._decode_filename(part.get_filename())
        if "attachment" not in disposition and not filename:
            return None

        content_type = part.get_content_type().lower()
        source = "attachment" if "attachment" in disposition or filename else "inline_attachment"
        if not filename:
            filename = "attachment.bin"
        fingerprint = b"\x1f".join(
            [
                source.encode("utf-8"),
                filename.encode("utf-8", errors="replace"),
                content_type.encode("ascii", errors="replace"),
                payload,
            ]
        )
        attachment_id = hashlib.sha256(fingerprint).hexdigest()[:32]
        return EmailAttachment(
            attachment_id=attachment_id,
            filename=filename,
            content_type=content_type,
            source=source,
            size_bytes=len(payload),
            data=payload,
        )

    def _media_from_html_data_urls(self, html: str, start_index: int) -> list[EmailMedia]:
        if not html:
            return []
        # 只解码正文中自带的图片数据，不请求远程图片地址。
        pattern = re.compile(
            r"data:(image/(?:jpeg|png|gif|webp));base64,([A-Za-z0-9+/=\s]+)",
            flags=re.IGNORECASE,
        )
        items = []
        for index, match in enumerate(pattern.finditer(html), start_index):
            content_type = match.group(1).lower()
            if content_type not in self.SUPPORTED_IMAGE_TYPES:
                continue
            try:
                payload = base64.b64decode(re.sub(r"\s+", "", match.group(2)), validate=True)
            except ValueError:
                continue
            extension = self.MEDIA_EXTENSIONS.get(content_type, ".img")
            items.append(
                self._build_media(
                    f"inline-data-{index}{extension}",
                    content_type,
                    "inline_data",
                    "",
                    payload,
                )
            )
        return items

    def _build_media(
        self, filename: str, content_type: str, source: str, content_id: str, payload: bytes
    ) -> EmailMedia:
        fingerprint = b"\x1f".join(
            [
                source.encode("utf-8"),
                filename.encode("utf-8", errors="replace"),
                content_id.encode("utf-8", errors="replace"),
                payload,
            ]
        )
        media_id = hashlib.sha256(fingerprint).hexdigest()[:32]
        return EmailMedia(
            media_id=media_id,
            filename=filename,
            content_type=content_type,
            source=source,
            content_id=content_id,
            size_bytes=len(payload),
            data=payload,
        )

    def _decode_filename(self, raw: str | None) -> str:
        if not raw:
            return ""
        return self._decode_mime_str(raw).strip()

    def _strip_html(self, html: str) -> str:
        """简单去除 HTML 标签，获取纯文本"""
        # 先处理换行标签
        html = re.sub(r"<br\s*/?>", "\n", html, flags=re.I)
        html = re.sub(r"</?p[^>]*>", "\n", html, flags=re.I)
        # 去掉其余标签
        html = re.sub(r"<[^>]+>", "", html)
        # 解码 HTML 实体
        import html as html_mod

        return html_mod.unescape(html).strip()
