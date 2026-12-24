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

    # 可从 MIME 部件或正文内嵌数据中提取的图片类型。
    SUPPORTED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
    # 可作为媒体交给后续处理的视频类型。
    SUPPORTED_VIDEO_TYPES = {"video/mp4", "video/quicktime", "video/webm", "video/x-msvideo"}
    # 源文件名缺失时，由 MIME 类型推导备用扩展名。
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
        """保存 IMAP 连接参数，登录在显式连接或进入上下文时进行。"""
        # 接收邮件的 IMAP 主机名。
        self.server = server
        # IMAP 服务器的 SSL 连接端口。
        self.port = port
        # 登录收件服务器的邮箱账号。
        self.account = account
        # 邮箱登录凭据，禁止写入收件日志。
        self.password = password
        # IMAP 连接超时时间，单位为秒，最少 5 秒。
        self.timeout = max(5.0, float(timeout))
        # 当前 IMAP 会话，未连接或退出后为 None。
        self._conn = None

    def connect(self):
        """建立 SSL 连接并登录"""
        self._conn = imaplib.IMAP4_SSL(self.server, self.port, timeout=self.timeout)
        self._conn.login(self.account, self.password)

    async def connect_async(self):
        """在线程池中建立 IMAP 连接，避免阻塞事件循环。"""
        await asyncio.to_thread(self.connect)

    def disconnect(self):
        """尝试登出服务器，无论登出是否成功都释放本地会话引用。"""
        if self._conn:
            try:
                self._conn.logout()
            except Exception:
                pass
            finally:
                self._conn = None

    async def disconnect_async(self):
        """在线程中完成登出，避免服务器响应拖慢事件循环。"""
        await asyncio.to_thread(self.disconnect)

    def select_folder(self, folder: str = "INBOX") -> str:
        """选中邮箱文件夹并读取 UIDVALIDITY，缺少有效值时停止按 UID 扫描。"""
        status, _ = self._conn.select(folder)
        if status != "OK":
            raise RuntimeError(f"无法选择邮箱文件夹: {folder}")
        _, values = self._conn.response("UIDVALIDITY")
        value = values[0].decode("ascii") if values and values[0] else ""
        if not value.isdigit():
            raise RuntimeError("IMAP 未返回有效 UIDVALIDITY")
        return value

    def search_uids(self, after_uid: int, since_date: date | None = None) -> list[int]:
        """从游标的下一个 UID 开始搜索，可指定最早日期，结果按编号升序排列。"""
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
        """按 UID 下载原始报文和服务器收件时间，未能取得时间时返回空串。"""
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
        """提取 FETCH 响应中的 INTERNALDATE 并转为本地时间。"""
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
        """按 UID 追加已读标记，保留原有的其他邮件标记。"""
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
        """进入上下文时登录并返回可用的收件客户端。"""
        self.connect()
        return self

    def __exit__(self, *args):
        """离开上下文时登出，即使收件过程发生异常也执行清理。"""
        self.disconnect()

    def fetch_unread(self) -> list[ParsedEmail]:
        """按当前会话的邮件序号拉取收件箱未读邮件，优先采用服务器收件时间。"""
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
            if parsed and not parsed.excluded_from_support:
                parsed.received_at = self._internal_date(msg_data) or parsed.received_at
                parsed.imap_uid = eid.decode("ascii", errors="ignore")
                emails.append(parsed)

        return emails

    async def fetch_unread_async(self) -> list[ParsedEmail]:
        """异步拉取未读邮件，不阻塞事件循环。"""
        return await asyncio.to_thread(self.fetch_unread)

    def mark_seen(self, imap_uid: str):
        """兼容旧收件流程，使用 fetch_unread 保存的会话内邮件序号追加已读标记。"""
        if self._conn and imap_uid:
            self._conn.store(imap_uid.encode("ascii"), "+FLAGS", "\\Seen")

    async def mark_seen_async(self, imap_uid: str):
        """在线程中按旧收件流程的邮件序号同步已读状态。"""
        await asyncio.to_thread(self.mark_seen, imap_uid)

    def _parse_raw_email(self, raw_bytes: bytes) -> ParsedEmail:
        """解析邮件头和 MIME 结构，分别保留正文、媒体、附件及地址核验结果。"""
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
            bulk=bool(msg.get("List-Unsubscribe"))
            or str(msg.get("Precedence", "")).strip().lower() in {"bulk", "list", "junk"},
            body_text=body_text.strip(),
            body_html=body_html,
            received_at=received_at,
            in_reply_to=in_reply_to,
            media=media_items,
            attachments=attachment_items,
        )

    def parse_raw_email(self, raw_bytes: bytes) -> ParsedEmail:
        """供本地任务直接解析暂存的原始报文，无需重新连接邮箱。"""
        return self._parse_raw_email(raw_bytes)

    @staticmethod
    def extract_message_id(raw_bytes: bytes, raw_sha256: str = "") -> str:
        """从邮件头提取 Message-ID，缺失时使用原始报文摘要构造稳定标识。"""
        # 入队阶段只取头部。正文或嵌套附件损坏时由独立的处理任务负责重试。
        msg = BytesHeaderParser().parsebytes(raw_bytes)
        message_id = str(msg.get("Message-ID", "")).strip().strip("<>")
        if message_id:
            return message_id
        digest = (raw_sha256 or hashlib.sha256(raw_bytes).hexdigest())[:32]
        return f"generated-{digest}@local"

    @staticmethod
    def _format_imap_date(value: date) -> str:
        """为 SINCE 查询生成形如 05-Jan-2026 的日期。"""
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
        """按 MIME 类型和内容标识区分内嵌媒体与附件，不支持的类型返回 None。"""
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
        """提取附件的来源、名称和内容，生成可在同一邮件内复用的附件编号。"""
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
        """从 HTML 中提取可解码的 Base64 图片，跳过格式错误的内容。"""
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
        """根据来源、文件名、内容标识和原始字节生成媒体编号并封装文件信息。"""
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
        """解码 MIME 文件名并去除两端空白，缺失时返回空串。"""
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
