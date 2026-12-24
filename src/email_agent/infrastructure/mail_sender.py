"""
SMTP 模块：通过阿里企业邮箱发送回复
"""

import re
import smtplib
import uuid
from dataclasses import dataclass
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from enum import Enum
from pathlib import Path

from email_agent.domain.mail_jobs import DeliveryCancelledError
from email_agent.domain.product_apps import AppContext, identify_app


class SmtpOutcome(str, Enum):
    """区分 SMTP 是否接受了邮件，供调用方决定能否重试。"""

    # 服务器已接受邮件，尚不能据此确认邮件抵达客户收件箱。
    ACCEPTED = "accepted"
    # 连接或登录阶段失败，邮件尚未提交，可安排重试。
    SAFE_FAILURE = "safe_failure"
    # 无法确认服务器是否已接受，重发前需人工核实。
    UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class SmtpDeliveryResult:
    """一次 SMTP 提交的结果和诊断信息。"""

    # 决定后续记账、重试或人工核验的投递结果。
    outcome: SmtpOutcome
    # 失败时的异常摘要，成功时默认为空。
    detail: str = ""


def normalize_customer_terms(text: str, *, app: AppContext | None = None) -> str:
    """只转换国内端称谓，保留审核人的明确应用名，设备不明时使用中性称呼。"""
    normalized = str(text or "")
    context = app or identify_app(normalized)
    overseas = f"{context.target} APP" if context.target else "management app"
    patterns = (
        r"微信小程序\s*[\"'“‘]?云网管[\"'”’]?",
        r"微信\s*[\"'“‘]?云网管[\"'”’]?\s*小程序",
        r"微信小程序",
        r"WeChat\s+(?:Mini[\s-]+Program|Mini[\s-]+App|applet)(?:[ ]+[\"'“‘]Cloud Management[\"'”’])?",
    )
    for pattern in patterns:
        normalized = re.sub(pattern, overseas, normalized, flags=re.IGNORECASE)
    return normalized


class MailSender:
    """阿里企业邮箱 SMTP 客户端"""

    def __init__(
        self, server: str, port: int, account: str, password: str, sender_name: str = "AI售后助手"
    ):
        """保存发件账号和显示名，仅在投递时建立 SMTP 连接。"""
        # 提交外发回复的 SMTP 主机名。
        self.server = server
        # SMTP 服务器的 SSL 连接端口。
        self.port = port
        # 用于登录和填写 From 邮件头的发件地址。
        self.account = account
        # SMTP 登录凭据，不应写入草稿和审计记录。
        self.password = password
        # 客户在发件人栏看到的名称。
        self.sender_name = sender_name

    def send_reply(
        self,
        to_address: str,
        subject: str,
        body: str,
        in_reply_to: str = "",
        format_type: str = "plain",
    ) -> bool:
        """
        发送回复邮件

        参数:
            to_address: 收件人地址
            subject: 邮件主题（会自动加 Re:）
            body: 邮件正文
            in_reply_to: 原邮件 Message-ID（用于邮件线程关联）
            format_type: "plain" 纯文本 或 "html"

        返回: 成功 True / 失败 False
        """
        message = self.build_reply_message(to_address, subject, body, in_reply_to, "", format_type)
        result = self.deliver_message(message, 30, lambda: None)
        return result.outcome == SmtpOutcome.ACCEPTED

    def build_reply_message(
        self,
        to_address: str,
        subject: str,
        body: str,
        in_reply_to: str = "",
        email_message_id: str = "",
        format_type: str = "plain",
    ):
        """构造带有会话关联信息的回复，HTML 邮件同时附带纯文本版本。"""
        reply_subject = self.build_reply_subject(subject)
        body = normalize_customer_terms(body, app=identify_app(f"{subject}\n{body}"))
        if format_type == "html":
            msg = MIMEMultipart("alternative")
            msg.attach(MIMEText(self._strip_html(body), "plain", "utf-8"))
            msg.attach(MIMEText(body, "html", "utf-8"))
        else:
            msg = MIMEText(body, "plain", "utf-8")
        msg["From"] = formataddr((self.sender_name, self.account))
        msg["To"] = to_address
        msg["Subject"] = reply_subject
        msg["Date"] = datetime.now().strftime("%a, %d %b %Y %H:%M:%S +0800")
        # 回复使用自己的 Message-ID，原邮件 ID 写入关联头，方便客户端归入同一会话。
        if email_message_id:
            msg["Message-ID"] = email_message_id
        if in_reply_to:
            msg["In-Reply-To"] = f"<{in_reply_to.strip('<>')}>"
            msg["References"] = f"<{in_reply_to.strip('<>')}>"
        return msg

    def deliver_message(self, message, timeout: float, before_send) -> SmtpDeliveryResult:
        """登录后调用 before_send 再提交邮件，区分可重试失败和结果未知。"""
        # 连接或登录失败时尚未提交邮件，可以安全重试。
        try:
            smtp = smtplib.SMTP_SSL(self.server, self.port, timeout=timeout)
            smtp.login(self.account, self.password)
        except Exception as exc:
            return SmtpDeliveryResult(SmtpOutcome.SAFE_FAILURE, self._safe_error(exc))
        try:
            before_send()
            smtp.send_message(message)
            return SmtpDeliveryResult(SmtpOutcome.ACCEPTED)
        except DeliveryCancelledError:
            # 回调已在账本中撤销本次投递，禁止将其误报为结果未知。
            raise
        except Exception as exc:
            return SmtpDeliveryResult(SmtpOutcome.UNCERTAIN, self._safe_error(exc))
        finally:
            try:
                smtp.quit()
            except Exception:
                pass

    @staticmethod
    def _safe_error(exc: Exception) -> str:
        """将异常类型及消息截取至 1000 字符，供记录投递失败原因。"""
        return f"{type(exc).__name__}: {exc}"[:1000]

    def save_draft(
        self,
        to_address: str,
        subject: str,
        body: str,
        draft_dir: str = "./drafts",
        message_id: str = "",
        filepath: str = "",
    ) -> str:
        """保存结构化待审核草稿；可使用固定路径覆盖人工编辑版本。"""
        Path(draft_dir).mkdir(parents=True, exist_ok=True)

        if filepath:
            target = Path(filepath)
        else:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            safe_address = re.sub(r"[^a-zA-Z0-9_.-]", "_", to_address.replace("@", "_at_"))
            # 两个审核窗口可以在同一时刻保存，必须先写各自的文件再竞争数据库中的版本。
            target = Path(draft_dir) / f"{timestamp}_{safe_address[:100]}_{uuid.uuid4().hex}.txt"

        reply_subject = self.build_reply_subject(subject)
        body = normalize_customer_terms(body, app=identify_app(f"{subject}\n{body}"))
        content = f"""Message-ID: {message_id}
收件人: {to_address}
主题: {reply_subject}
生成时间: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
状态: 待审核
---
{body}
---
[此草稿由 AI 生成，请审核后发送]
"""
        target.write_text(content, encoding="utf-8")
        return str(target)

    @staticmethod
    def read_draft_body(filepath) -> str:
        """读取草稿分隔线之间的人工可编辑正文。"""
        text = filepath.read_text(encoding="utf-8")
        # 技术说明可能自己使用 Markdown 分隔线，只识别文件最外层的两条。
        _, opening, rest = text.partition("\n---\n")
        body, closing, _ = rest.rpartition("\n---\n")
        if not opening or not closing:
            raise ValueError(f"草稿格式无效: {filepath}")
        return body.strip()

    @staticmethod
    def draft_body(row) -> str:
        """兼容旧版磁盘草稿。已发送邮件只取已确认的正文，避免误读后改的文件。"""
        if row["status"] == "draft_ready" and row["draft_path"]:
            path = Path(row["draft_path"])
            try:
                if path.is_file():
                    return MailSender.read_draft_body(path)
            except FileNotFoundError:
                # 另一个审核窗口已提交新文件并移除旧文件，当前行仍有原快照。
                pass
        return row["draft_text"] or ""

    @staticmethod
    def build_reply_subject(original_subject: str) -> str:
        """根据客户原主题生成回复主题，避免重复添加回复前缀。"""
        subject = re.sub(r"[\r\n]+", " ", str(original_subject or "")).strip()
        if not subject or subject == "(无主题)":
            subject = "客户技术问题"

        reply_prefix = re.compile(r"^(?:re|回复|答复|回覆)\s*[:：]\s*", re.IGNORECASE)
        if reply_prefix.match(subject):
            subject = reply_prefix.sub("", subject, count=1).strip() or "客户技术问题"
        return f"Re: {subject}"

    @staticmethod
    def _strip_html(html: str) -> str:
        """为 HTML 回复生成纯文本备选正文，保留段落换行并还原转义字符。"""
        import re

        html = re.sub(r"<br\s*/?>", "\n", html, flags=re.I)
        html = re.sub(r"</?p[^>]*>", "\n", html, flags=re.I)
        html = re.sub(r"<[^>]+>", "", html)
        import html as html_mod

        return html_mod.unescape(html).strip()
