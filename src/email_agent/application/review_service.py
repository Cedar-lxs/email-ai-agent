"""草稿人工审核应用服务。"""

from pathlib import Path

from email_agent.application.delivery_service import DeliveryUncertainError
from email_agent.domain.mail_jobs import DeliveryStatus
from email_agent.infrastructure.mail_sender import MailSender, SmtpOutcome


class PendingDeliveryError(ValueError):
    """已有一笔结果待确认的投递，不能继续操作草稿。"""


class ReviewService:
    def __init__(self, db, delivery, draft_dir):
        self.db = db
        self.delivery = delivery
        self.sender = delivery.sender
        self.draft_dir = str(draft_dir)

    def uncertain_delivery(self, message_id: str):
        active = self.delivery.store.get_active_delivery_for_message(message_id)
        return active if active and active["status"] == DeliveryStatus.UNCERTAIN.value else None

    def require_draft(self, message_id: str):
        row = self.db.get_email(message_id)
        if not row:
            raise ValueError(f"找不到邮件: {message_id}")
        # 每次操作都复核数据库状态，避免从过期审核页继续编辑或批准已处理的草稿。
        if self.uncertain_delivery(message_id):
            raise PendingDeliveryError("该邮件有待确认的投递，请先在异常处理中心核实发送结果")
        if row["status"] != "draft_ready":
            raise ValueError(f"邮件状态不是 draft_ready，而是 {row['status']}")
        return row

    @staticmethod
    def draft_body(row) -> str:
        # 优先读取磁盘上的最新编辑内容，文件缺失时回退到数据库中的正文。
        path = Path(row["draft_path"] or "")
        if path.is_file():
            return MailSender.read_draft_body(path)
        return row["draft_text"] or ""

    def edit(self, message_id: str, body: str):
        row = self.require_draft(message_id)
        body = body.strip()
        if not body or len(body) > 50000:
            raise ValueError("回复正文不能为空且不能超过 50000 字符")
        path = self.sender.save_draft(
            row["sender"],
            row["subject"],
            body,
            self.draft_dir,
            message_id=message_id,
            filepath=row["draft_path"] or "",
        )
        self.db.update_status(message_id, "draft_ready", body, path, "人工已编辑")
        return path

    def approve(self, message_id: str, actor: str = "cli", body: str | None = None):
        # 审核页允许修改后直接批准，需先保存本次提交的正文再准备投递。
        if body is not None:
            self.edit(message_id, body)
        row = self.require_draft(message_id)
        body = self.draft_body(row)
        # 为尚未关联队列任务的旧草稿补建任务，沿用统一的投递审计流程。
        job = self.delivery.store.ensure_review_job(
            message_id,
            getattr(self.sender, "account", "") or "manual-review",
            actor,
        )
        delivery_id = self.delivery.prepare_reply(
            job_id=job["id"],
            business_message_id=message_id,
            recipient=row["sender"],
            subject=row["subject"],
            body=body,
            in_reply_to=message_id,
            created_by=actor,
        )
        result = self.delivery.send_prepared(delivery_id, manual_approval=True)
        # 仅在确认未提交给 SMTP 时恢复待审核状态。结果未知的投递需先核实。
        if result.outcome == SmtpOutcome.SAFE_FAILURE:
            self.delivery.store.restore_draft_after_safe_failure(
                job["id"], actor, result.detail or "SMTP 尚未开始发送"
            )
            self.db.record_error(message_id, "人工批准后 SMTP 发送失败", keep_status=True)
            raise RuntimeError("发送失败，草稿保持待审核状态，可稍后重试")
        if result.outcome == SmtpOutcome.UNCERTAIN:
            raise DeliveryUncertainError("SMTP 发送结果未知，等待人工确认")

    def reject(self, message_id: str, reason: str = "人工拒绝"):
        self.require_draft(message_id)
        self.db.update_status(message_id, "rejected", notes=reason)

    def delete(self, message_ids: list[str]) -> list[str]:
        return self.db.delete_emails(message_ids)
