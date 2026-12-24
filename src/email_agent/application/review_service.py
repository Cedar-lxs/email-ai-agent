"""草稿人工审核应用服务。"""

from pathlib import Path

from email_agent.application.delivery_service import DeliveryUncertainError
from email_agent.domain.mail_jobs import DeliveryStatus
from email_agent.domain.product_apps import identify_app
from email_agent.infrastructure.mail_sender import MailSender, SmtpOutcome, normalize_customer_terms


class PendingDeliveryError(ValueError):
    """已有一笔结果待确认的投递，不能继续操作草稿。"""


class ReviewService:
    """按草稿状态和版本控制人工编辑、批准发送、拒绝与删除。"""

    def __init__(self, db, delivery, draft_dir):
        """绑定审核所用的邮件库、投递流程和草稿目录。"""
        # 保存原邮件、当前草稿及审核相关错误记录。
        self.db = db
        # 管理投递账本、草稿版本及批准后的 SMTP 提交。
        self.delivery = delivery
        # 使用投递服务的发件身份生成草稿文件。
        self.sender = delivery.sender
        # 草稿文件存放目录，旧文件清理仅限该目录下的文件。
        self.draft_dir = str(draft_dir)

    def uncertain_delivery(self, message_id: str):
        """查找仍需人工核实发送结果的活动投递，无此记录时返回 None。"""
        active = self.delivery.store.get_active_delivery_for_message(message_id)
        return active if active and active["status"] == DeliveryStatus.UNCERTAIN.value else None

    def validate_address(self, message_id: str) -> str:
        """将待回复地址与原邮件信息核对，地址有歧义时中止审批。"""
        from email_agent.application.recipient_guard import validate_review_recipient

        return validate_review_recipient(self.db, self.delivery.store, message_id)

    def require_draft(self, message_id: str):
        """仅允许操作仍待审核且没有活动投递的草稿。"""
        row = self.db.get_email(message_id)
        if not row:
            raise ValueError(f"找不到邮件: {message_id}")
        # 每次操作都复核数据库状态，避免从过期审核页继续编辑或批准已处理的草稿。
        active = self.delivery.store.get_active_delivery_for_message(message_id)
        if active and active["status"] == DeliveryStatus.UNCERTAIN.value:
            raise PendingDeliveryError("该邮件有待确认的投递，请先在异常处理中心核实发送结果")
        if active:
            raise ValueError("已登记投递，请刷新后核对发送状态")
        if row["status"] != "draft_ready":
            raise ValueError(f"邮件状态不是 draft_ready，而是 {row['status']}")
        return row

    @staticmethod
    def draft_body(row) -> str:
        """优先读取草稿文件，文件不存在时使用数据库保存的正文。"""
        return MailSender.draft_body(row)

    def review_snapshot(self, row):
        """已登记投递时展示冻结的正文，不能再展示可变草稿。"""
        store = self.delivery.store
        delivery = store.get_active_delivery_for_message(row["message_id"])
        if delivery:
            status = {
                DeliveryStatus.UNCERTAIN.value: "awaiting_confirmation",
                DeliveryStatus.ACCEPTED.value: "replied",
            }.get(delivery["status"], delivery["status"])
            return status, delivery["body"], None
        body = self.draft_body(row)
        version = store.review_version(row, body) if row["status"] == "draft_ready" else None
        return row["status"], body, version

    @staticmethod
    def _validated_body(body: str, row) -> str:
        """统一换行及客户用语，拒绝空正文和超过 50000 字符的内容。"""
        if not isinstance(body, str):
            raise ValueError("回复正文必须是文本")
        app = identify_app(f"{row['subject']}\n{row['original_body'] or ''}")
        body = normalize_customer_terms(
            body.strip().replace("\r\n", "\n").replace("\r", "\n"), app=app
        )
        if not body or len(body) > 50000:
            raise ValueError("回复正文不能为空且不能超过 50000 字符")
        return body

    def _discard_file(self, path):
        """尝试删除指定的本地草稿副本，文件系统异常不影响已提交的审核。"""
        if not path:
            return
        try:
            file = Path(path)
            if file.parent.resolve() == Path(self.draft_dir).resolve() and file.is_file():
                file.unlink()
        except OSError:
            # 草稿已经换版或删除，清理旧副本失败不改变数据库提交结果。
            pass

    def _save(self, row, body, version):
        """先写新文件，再按旧版本更新数据库引用，返回新路径和版本。"""
        # 新文件成功写入后再以版本校验切换引用。竞争失败不能覆盖已批准的文件。
        message_id = row["message_id"]
        path = self.sender.save_draft(
            row["sender"],
            row["subject"],
            body,
            self.draft_dir,
            message_id=message_id,
        )
        try:
            new_version = self.delivery.store.save_review_edit(message_id, version, body, path)
        except Exception:
            self._discard_file(path)
            raise
        self._discard_file(row["draft_path"])
        return path, new_version

    def save_operator_draft(
        self, row, body: str, *, version: str, actor: str, intent, detected, evidence
    ):
        """将重新生成的正文交给现有审核流程，版本冲突时仅清理本次写出的文件。"""
        from email_agent.application.recipient_guard import recipient_details

        body = self._validated_body(body, row)
        message_id = row["message_id"]
        # 后台复查暂存原件，业务表中的发件人及版本在独立写事务内再核验。
        details = recipient_details(self.delivery.store, message_id, row["sender"])
        if details["address_warning"] or details["resolved_recipient"] != row["sender"]:
            raise ValueError("收件地址已变化，请刷新核对")
        path = self.sender.save_draft(
            row["sender"], row["subject"], body, self.draft_dir, message_id=message_id
        )
        try:
            self.delivery.store.save_operator_draft(
                message_id,
                version,
                body=body,
                path=path,
                actor=actor,
                category=intent.intent,
                detected=detected,
                trace=evidence.trace,
                hit_count=evidence.hit_count,
            )
        except Exception:
            self._discard_file(path)
            raise

    def save_edit(self, message_id: str, body: str, *, version: str | None = None):
        """校验并保存修改，向工作台返回规范化正文和新版本。"""
        row = self.require_draft(message_id)
        body = self._validated_body(body, row)
        if version is None:
            version = self.delivery.store.review_version(row)
        _, new_version = self._save(row, body, version)
        return body, new_version

    def edit(self, message_id: str, body: str):
        """以当前数据库版本保存编辑后的草稿，返回文件路径。"""
        row = self.require_draft(message_id)
        version = self.delivery.store.review_version(row)
        path, _ = self._save(row, self._validated_body(body, row), version)
        return path

    def approve(
        self,
        message_id: str,
        actor: str = "cli",
        body: str | None = None,
        *,
        version: str | None = None,
    ):
        """复核收件人和草稿版本，登记审核人确认的正文后提交发送。"""
        recipient = self.validate_address(message_id)
        row = self.require_draft(message_id)
        if recipient != row["sender"]:
            raise ValueError("收件人已变更，请重新核对原邮件")
        previous = self.draft_body(row)
        current = self.delivery.store.review_version(row, previous)
        if version is not None and version != current:
            raise ValueError("草稿已被修改，请刷新后重新审核")
        # 直接使用审核人确认的正文，后续绝不从可变文件重新加载作为投递内容。
        body = self._validated_body(previous if body is None else body, row)
        # 为尚未关联队列任务的旧草稿补建任务，沿用统一的投递审计流程。
        job = self.delivery.store.ensure_review_job(
            message_id,
            getattr(self.sender, "account", "") or "manual-review",
            actor,
        )
        if body != previous or body != row["draft_text"]:
            _, current = self._save(row, body, current)
        delivery_id = self.delivery.prepare_reply(
            job_id=job["id"],
            business_message_id=message_id,
            recipient=recipient,
            subject=row["subject"],
            body=body,
            in_reply_to=message_id,
            created_by=actor,
            review_version=current,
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

    def reject(
        self,
        message_id: str,
        reason: str = "人工拒绝",
        *,
        version: str | None = None,
        actor: str = "cli",
    ):
        """按版本拒绝当前草稿，已退回工单的旧草稿副本仅在事务成功后清理。"""
        row = self.require_draft(message_id)
        if version is None:
            version = self.delivery.store.review_version(row)
        status = self.delivery.store.reject_review(message_id, reason, version, actor)
        if status == "escalated":
            self._discard_file(row["draft_path"])
        return status

    def delete(
        self, message_ids: list[str], *, version: str | None = None, draft_only: bool = False
    ) -> list[str]:
        """按审核条件删除记录并清理关联草稿文件，返回实际删除的邮件标识。"""
        rows = self.delivery.store.delete_reviews(message_ids, version, draft_only=draft_only)
        for row in rows:
            self._discard_file(row["draft_path"])
        return [row["message_id"] for row in rows]
