"""出站回复的登记、SMTP 投递及结果核实。"""

import hashlib
import uuid

from email_agent.application.recipient_guard import recipient_details
from email_agent.domain.mail_address import validate_recipient
from email_agent.domain.mail_jobs import DeliveryCancelledError, DeliveryStatus
from email_agent.infrastructure.mail_sender import SmtpOutcome


class AutomaticDeliveryPaused(DeliveryCancelledError):
    """工作台已停止自动发送，待发正文已经存入审核队列。"""


class DeliveryUncertainError(RuntimeError):
    """SMTP 结果不明确，需人工核对是否已发出。"""
    pass


class DeliveryService:
    """在联系 SMTP 服务器前登记投递内容，并按发送结果更新账本。"""

    def __init__(self, store, sender, smtp_timeout: float = 30, send_lease_seconds: int = 600):
        """绑定同一邮箱的投递记录和发信客户端，配置发送时限。"""
        # 负责投递状态流转及同一封原邮件的防重复检查。
        self.store = store
        # 使用当前邮箱身份构造并提交 SMTP 邮件。
        self.sender = sender
        # SMTP 操作超时秒数，超时后需根据发送阶段判断能否安全重试。
        self.smtp_timeout = float(smtp_timeout)
        # 发送中的任务占用时长，单位为秒。
        self.send_lease_seconds = int(send_lease_seconds)

    def _message_id(self) -> str:
        """为本次出站邮件生成独立的 Message-ID，优先使用发信邮箱域名。"""
        domain = str(getattr(self.sender, "account", "") or "local").partition("@")[2]
        return f"<ea-{uuid.uuid4().hex}@{domain or 'local'}>"

    def _check_origin(self, job_id, message_id, recipient):
        """校验收件地址、原邮件及任务归属，拒绝跨邮箱或非允许文件夹的投递。"""
        validate_recipient(recipient)
        if job_id:
            job = self.store.get_job(job_id)
            if not job or job["message_id"] != message_id:
                raise ValueError("原邮件与投递任务不匹配")
            if job["account"] != self.sender.account or job["folder"] not in (
                "INBOX",
                "__manual_review__",
            ):
                raise ValueError("投递任务不属于当前邮箱或文件夹")
        if self.store.account and self.store.account != self.sender.account:
            raise ValueError("发信邮箱与运行目录不匹配")

    def _check_delivery(self, delivery):
        """复核待发记录的来源，在启用原件暂存时核对邮件头中的地址。"""
        self._check_origin(
            delivery["job_id"], delivery["business_message_id"], delivery["recipient"]
        )
        # 旧版生成的待发记录和授权重发也必须通过原始邮件头核对。
        if self.store.spool is not None:
            details = recipient_details(
                self.store, delivery["business_message_id"], delivery["recipient"]
            )
            if details["address_warning"]:
                raise ValueError(details["address_warning"])

    def prepare_reply(
        self,
        *,
        job_id,
        business_message_id,
        recipient,
        subject,
        body,
        in_reply_to,
        created_by,
        supersedes_id=None,
        review_version=None,
    ):
        """检查重复投递并固化回复内容和摘要，返回待发送的投递编号。"""
        self._check_origin(job_id, business_message_id, recipient)
        # 以原邮件标识关联投递记录，自动回复和人工批准共用同一条防重复发送规则。
        active = self.store.get_active_delivery_for_message(business_message_id)
        if active and active["status"] == DeliveryStatus.UNCERTAIN.value:
            raise ValueError("该邮件存在待确认投递，必须先人工确认")
        if active and active["status"] == DeliveryStatus.ACCEPTED.value:
            raise ValueError("该邮件已经发送，不能创建第二次投递")
        if active:
            raise ValueError("该邮件已经存在活动投递记录")
        return self.store.create_delivery(
            job_id=job_id,
            business_message_id=business_message_id,
            email_message_id=self._message_id(),
            recipient=recipient,
            subject=subject,
            body=body,
            in_reply_to=in_reply_to,
            body_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
            created_by=created_by,
            supersedes_id=supersedes_id,
            **({"review_version": review_version} if review_version is not None else {}),
        )

    def send_prepared(self, delivery_id: str, *, manual_approval: bool = False):
        """提交已登记的回复，分别记录服务器接受、安全失败或结果待确认。"""
        delivery = self.store.require_delivery(delivery_id, DeliveryStatus.PREPARED)
        self._check_delivery(delivery)
        # 从投递记录还原已确定的收件人、正文和 Message-ID，避免发送时再读取可变草稿。
        message = self.sender.build_reply_message(
            delivery["recipient"],
            delivery["subject"],
            delivery["body"],
            delivery["in_reply_to"],
            delivery["email_message_id"],
        )

        def before_send():
            """在发送前再次检查自动发送权限，若权限撤回则转入人工审核。"""
            # 用调用入口区分人工审批和自动发送，审核人也可能恰好名为 auto。
            allowed = self.store.mark_delivery_sending(
                delivery_id, self.send_lease_seconds, automatic=not manual_approval
            )
            if not allowed:
                # 在事务提交后中止 SMTP 调用，避免异常回滚刚保存的草稿。
                raise AutomaticDeliveryPaused("自动发送已停止，回复已转为待审核草稿")

        result = self.sender.deliver_message(
            message, timeout=self.smtp_timeout, before_send=before_send
        )
        if result.outcome == SmtpOutcome.ACCEPTED:
            self.store.accept_delivery(delivery_id, result.detail)
        elif result.outcome == SmtpOutcome.SAFE_FAILURE:
            self.store.fail_delivery_safely(delivery_id, result.detail)
        else:
            # 未收到明确结果时，远端可能已接受邮件，需要人工核实后才能继续。
            self.store.mark_delivery_uncertain(delivery_id, result.detail)
        return result

    def confirm_sent(self, delivery_id: str, actor: str, reason: str):
        """登记人工核实的已发送结果和理由，不再调用 SMTP。"""
        if not str(actor).strip() or not str(reason).strip():
            raise ValueError("确认发送必须填写操作者和原因")
        self.store.require_delivery(delivery_id, DeliveryStatus.UNCERTAIN)
        self.store.accept_delivery(delivery_id, f"人工确认: {reason}", actor=actor, reason=reason)
        return self.store.get_delivery(delivery_id)

    def authorize_resend(self, delivery_id: str, actor: str, reason: str):
        """为结果待确认的投递创建替代记录并立即重发，保留授权人和原因。"""
        if not str(actor).strip() or not str(reason).strip():
            raise ValueError("授权重发必须填写操作者和原因")
        original = self.store.require_delivery(delivery_id, DeliveryStatus.UNCERTAIN)
        self._check_delivery(original)
        # 授权重发会生成新的 Message-ID，并保留与原投递记录的关联，便于追溯。
        replacement_id = self.store.replace_uncertain_delivery(
            delivery_id,
            email_message_id=self._message_id(),
            actor=actor,
            reason=reason,
        )
        result = self.send_prepared(replacement_id, manual_approval=True)
        if result.outcome == SmtpOutcome.SAFE_FAILURE and original["job_id"]:
            self.store.dead_letter_authorized_resend(
                original["job_id"],
                actor,
                result.detail or "SMTP 尚未开始发送",
            )
        return replacement_id, result
