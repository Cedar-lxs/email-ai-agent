"""用独立数据库连接模拟 Web 与常驻收件进程，SMTP 只使用测试替身。"""

import asyncio
import hashlib
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.delivery_service import DeliveryService, DeliveryUncertainError
from email_agent.application.email_service import EmailAgent
from email_agent.application.mail_worker import MailJobWorker
from email_agent.application.monitoring_service import MonitoringService
from email_agent.application.review_service import ReviewService
from email_agent.domain.mail_jobs import JobLeaseLostError, JobStatus, current_job_lease
from email_agent.domain.models import IntentResult, KnowledgeHit, ParsedEmail
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.dingtalk import DingTalkNotifier
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.mail_sender import MailSender
from email_agent.infrastructure.monitoring_store import MonitoringStore
from email_agent.web.app import create_app


class WorkflowModeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.db = EmailDB(str(root / "mail.db"))
        self.addCleanup(self.db.conn.close)
        self.web_db = EmailDB(self.db.db_path)
        self.addCleanup(self.web_db.conn.close)
        self.web_db.set_setting("workflow_mode", "full_auto")
        self.store = MailJobStore(self.db)
        self.sender = MailSender("smtp.test", 465, "service@example.org", "test")
        self.delivery = DeliveryService(self.store, self.sender)
        self.review = ReviewService(self.db, self.delivery, root / "drafts")
        self.worker = self.make_worker(root)
        self.email = ParsedEmail("m1", "Link down", "user@example.org", "", "No link", "", "")
        smtp = patch("email_agent.infrastructure.mail_sender.smtplib.SMTP_SSL")
        self.smtp = smtp.start().return_value
        self.addCleanup(smtp.stop)

    def make_worker(self, root):
        agent = EmailAgent.__new__(EmailAgent)
        agent.db = self.db
        agent.logger = Mock()
        agent.config = {
            "workflow": {
                "mode": "semi_auto",
                "auto_reply_types": ["网络连接"],
                "always_human_types": ["业务问题"],
            },
            "mail": {"account": self.sender.account},
        }
        agent.mode = "full_auto"
        agent.web_search_config = {"allowed_intents": ["网络连接"]}
        agent.sender = self.sender
        agent.delivery = self.delivery
        agent.mail_jobs = self.store
        agent.draft_dir = str(root / "drafts")
        agent.top_k = 3
        agent.kb = agent.retriever = SimpleNamespace(
            store=SimpleNamespace(_identifiers=lambda text: []),
            retrieve=lambda *_: [KnowledgeHit("Check link", "manual", "A", 0.9)],
        )
        intent = IntentResult("网络连接", "neutral", "low", "No link", [], False)
        translated = {"subject": "离线", "body": "网络中断", "keywords": []}
        agent.ai = SimpleNamespace(
            analyze_intent_async=AsyncMock(return_value=intent),
            translate_for_retrieval_async=AsyncMock(return_value=translated),
            generate_reply_async=AsyncMock(return_value="Check the cable."),
            analyze_intent=Mock(return_value=intent),
            translate_for_retrieval=Mock(return_value=translated),
            generate_reply=Mock(return_value="Check the cable."),
        )
        return agent

    def claim_job(self):
        self.store.record_discovery(
            job_id="j1",
            account=self.sender.account,
            folder="INBOX",
            uid_validity="1",
            imap_uid=1,
            message_id="m1",
            raw_path="sample.eml",
            raw_sha256="hash",
        )
        self.store.claim_next("worker", 60)

    def web_client(self):
        web = SimpleNamespace(
            db=self.web_db,
            mode="full_auto",
            delivery=self.delivery,
            mail_jobs=self.store,
            sender=self.sender,
        )
        client = create_app(web, review=self.review, testing=True).test_client()
        password = "Example-Web!123"
        login = client.post(
            "/api/auth/setup",
            json={
                "username": "admin",
                "password": password,
                "confirm_password": password,
            },
        )
        self.assertEqual(login.status_code, 201)
        return client, {"X-CSRF-Token": login.get_json()["csrf_token"]}

    def test_web_mode_change_reaches_independent_worker_in_both_directions(self):
        client, headers = self.web_client()
        for mode in ("semi_auto", "full_auto"):
            result = client.put(
                "/api/settings/mode",
                json={"mode": mode},
                headers=headers,
            )
            self.assertEqual(result.status_code, 200)
            self.assertEqual(self.worker._can_auto_send(True, False), mode == "full_auto")
            self.assertEqual(self.worker.mode, mode)

    def test_invalid_or_unreadable_mode_never_reuses_full_auto(self):
        self.web_db.set_setting("workflow_mode", "invalid")
        self.assertFalse(self.worker._can_auto_send(True, False))
        self.worker.mode = "full_auto"
        with patch.object(self.db, "get_setting", side_effect=sqlite3.OperationalError("busy")):
            self.assertFalse(self.worker._can_auto_send(True, False))

    async def test_change_during_reply_generation_saves_a_draft_before_smtp(self):
        def generate(*args, **kwargs):
            self.web_db.set_setting("workflow_mode", "semi_auto")
            return "Check the cable."

        self.worker.ai.generate_reply_async.side_effect = generate
        await self.worker._process_email_async(self.email)
        self.smtp.login.assert_not_called()
        row = self.db.get_email("m1")
        self.assertEqual(row["status"], "draft_ready")
        self.assertEqual(self.db.parse_decision_trace(row)["mode"], "semi_auto")

    async def test_change_at_smtp_login_keeps_reviewable_body_and_allows_manual_approval(self):
        self.claim_job()
        self.smtp.login.side_effect = lambda *_: self.web_db.set_setting(
            "workflow_mode", "semi_auto"
        )
        status = await self.worker.process_job_email_async(self.email, "j1")
        self.smtp.send_message.assert_not_called()
        self.smtp.quit.assert_called_once()
        self.assertEqual(status, JobStatus.DRAFT_READY)
        self.assertEqual(self.store.get_job("j1")["status"], "draft_ready")
        self.assertIsNone(self.store.get_active_delivery_for_message("m1"))
        mail = self.db.get_email("m1")
        self.assertEqual(self.review.draft_body(mail), "Check the cable.")
        self.assertEqual(self.db.parse_decision_trace(mail)["mode"], "semi_auto")
        self.assertIn("semi_auto_mode", self.db.parse_decision_trace(mail)["blocking_reasons"])
        # 即使审核人的用户名恰好为 auto，明确批准的操作仍然是人工投递。
        self.review.approve("m1", actor="auto")
        self.smtp.send_message.assert_called_once()
        self.assertEqual(self.store.get_job("j1")["status"], "sent")

    def test_legacy_sync_path_also_stops_before_smtp_commit(self):
        self.smtp.login.side_effect = lambda *_: self.web_db.set_setting(
            "workflow_mode", "semi_auto"
        )
        self.worker._process_email(self.email)
        self.smtp.send_message.assert_not_called()
        self.assertIsNone(self.store.get_active_delivery_for_message("m1"))
        self.assertEqual(self.db.get_email("m1")["status"], "draft_ready")

    async def test_change_after_smtp_submission_cannot_undo_delivery(self):
        self.claim_job()
        self.smtp.send_message.side_effect = lambda *_: self.web_db.set_setting(
            "workflow_mode", "semi_auto"
        )
        status = await self.worker.process_job_email_async(self.email, "j1")
        self.assertEqual(status, JobStatus.SENT)
        self.smtp.send_message.assert_called_once()
        self.assertEqual(self.db.get_email("m1")["status"], "replied")
        self.assertFalse(self.worker._can_auto_send(True, False))

    def assert_risky_draft(self):
        self.smtp.login.assert_not_called()
        mail = self.db.get_email("m1")
        self.assertEqual(mail["status"], "draft_ready")
        self.assertIn(
            "business_or_high_risk", self.db.parse_decision_trace(mail)["blocking_reasons"]
        )

    async def test_risky_generated_instructions_cannot_be_sent_automatically(self):
        self.worker.ai.generate_reply_async.return_value = "Please perform a factory reset."
        await self.worker._process_email_async(self.email)
        self.assert_risky_draft()

    def test_generated_refund_promise_is_held_in_sync_mode(self):
        self.worker.ai.generate_reply.return_value = "We will issue a refund."
        self.worker._process_email(self.email)
        self.assert_risky_draft()

    async def test_business_request_only_in_extracted_attachment_is_held(self):
        self.worker._prepare_attachments_async = AsyncMock(
            return_value=([], "reason.txt: Please refund my order.", [])
        )
        await self.worker._process_email_async(self.email)
        self.assert_risky_draft()

    async def test_high_risk_action_in_image_text_is_held(self):
        self.worker._prepare_multimodal_async = AsyncMock(
            return_value=(None, "图片文字：请提供固件升级步骤。", 0)
        )
        await self.worker._process_email_async(self.email)
        self.assert_risky_draft()

    def simulate_expired_login(self):
        now = datetime(2026, 1, 1)
        self.store.clock = lambda: now

        def slow_login(*_):
            nonlocal now
            now += timedelta(seconds=601)

        self.smtp.login.side_effect = slow_login

    def test_expired_web_approval_returns_conflict_and_keeps_latest_edits(self):
        client, headers = self.web_client()
        self.db.mark_processed("m1", "Question", self.email.sender, status="draft_ready")
        self.simulate_expired_login()
        result = client.post("/api/mails/m1/approve", headers=headers, json={"body": "Edited."})
        self.smtp.send_message.assert_not_called()
        self.assertEqual(result.status_code, 409)
        self.assertIn("重新审核", result.get_json()["error"])
        self.assertEqual(self.review.draft_body(self.review.require_draft("m1")), "Edited.")

    def test_expired_authorized_resend_returns_conflict(self):
        client, headers = self.web_client()
        self.claim_job()
        self.db.mark_processed("m1", "Question", self.email.sender, status="draft_ready")
        original = self.delivery.prepare_reply(
            job_id="j1",
            business_message_id="m1",
            recipient=self.email.sender,
            subject="Question",
            body="Please check.",
            in_reply_to="m1",
            created_by="auto",
        )
        self.store.mark_delivery_sending(original, 60)
        self.store.mark_delivery_uncertain(original, "timeout")
        self.simulate_expired_login()
        result = client.post(
            f"/api/operations/deliveries/{original}/authorize-resend",
            headers=headers,
            json={"reason": "人工核实未发送"},
        )
        self.smtp.send_message.assert_not_called()
        self.assertEqual(result.status_code, 409)
        self.assertEqual(self.store.get_job("j1")["status"], "draft_ready")

    async def test_old_concurrent_entry_cannot_mark_recovered_draft_failed(self):
        self.worker.max_concurrent = 1
        self.simulate_expired_login()
        await self.worker._process_emails_concurrently([self.email])
        self.smtp.send_message.assert_not_called()
        self.assertEqual(self.db.get_email("m1")["status"], "draft_ready")

    async def test_manual_review_flag_allows_drafting_but_blocks_auto_delivery(self):
        self.worker.ai.analyze_intent_async.return_value.needs_human = True
        await self.worker._process_email_async(self.email)
        self.worker.ai.generate_reply_async.assert_awaited_once()
        self.assert_risky_draft()

    def test_business_request_identified_by_translation_blocks_local_auto_reply(self):
        self.email.body_text = "La connexion est coupée. Je voudrais un remboursement."
        self.worker.ai.translate_for_retrieval.return_value["body"] = "连接中断，希望退款。"
        self.worker._process_email(self.email)
        self.assert_risky_draft()

    def assert_uncertain_trace(self):
        row = self.db.get_email("m1")
        trace = self.db.parse_decision_trace(row)
        self.assertEqual(trace["action"], "awaiting_confirmation")
        self.assertEqual(trace["blocking_reasons"], ["smtp_uncertain"])
        self.assertEqual(trace["mode"], "full_auto")
        self.assertNotIn("private-diagnostic", str(trace))
        self.smtp.send_message.assert_called_once()

    async def test_uncertain_delivery_survives_mode_switch_in_another_task(self):
        self.claim_job()

        def lost_receipt(*_):
            self.web_db.set_setting("workflow_mode", "semi_auto")
            self.worker._refresh_workflow_mode()
            raise TimeoutError("private-diagnostic")

        self.smtp.send_message.side_effect = lost_receipt
        with self.assertRaises(DeliveryUncertainError):
            await self.worker.process_job_email_async(self.email, "j1")
        self.assertEqual(self.store.get_job("j1")["status"], "awaiting_confirmation")
        self.assert_uncertain_trace()

    def test_sync_uncertain_delivery_keeps_audit_reason(self):
        self.smtp.send_message.side_effect = TimeoutError("private-diagnostic")
        with self.assertRaises(DeliveryUncertainError):
            self.worker._process_email(self.email)
        self.assert_uncertain_trace()

    async def test_compatibility_batch_does_not_overwrite_uncertain_trace_with_failure(self):
        self.worker.max_concurrent = 1
        self.smtp.send_message.side_effect = TimeoutError("private-diagnostic")
        with patch.object(self.db, "mark_failed") as mark_failed:
            await self.worker._process_emails_concurrently([self.email])
        mark_failed.assert_not_called()
        self.assert_uncertain_trace()

    def test_manual_unknown_result_is_visible_and_blocks_further_draft_changes(self):
        client, headers = self.web_client()
        self.db.mark_processed("m1", "Question", self.email.sender, status="draft_ready")
        self.smtp.send_message.side_effect = TimeoutError("private-diagnostic")
        response = client.post("/api/mails/m1/approve", headers=headers, json={"body": "Edited."})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["status"], "awaiting_confirmation")
        for operation in ("save", "reject", "approve"):
            response = client.post(
                f"/api/mails/m1/{operation}",
                headers=headers,
                json={"body": "Changed.", "reason": "取消处理"},
            )
            self.assertEqual(response.status_code, 409)
        detail = client.get("/api/mails/m1", headers=headers).get_json()
        self.assertEqual(detail["delivery_status"], "awaiting_confirmation")
        self.assertEqual(detail["draft_body"], "Edited.")
        self.assertNotIn("private-diagnostic", str(detail))
        self.smtp.send_message.assert_called_once()

    def test_crash_recovery_exposes_pending_confirmation_until_operator_resolves_it(self):
        client, headers = self.web_client()
        self.claim_job()
        self.db.mark_processed("m1", "Question", self.email.sender)
        self.db.save_decision_trace("m1", {"action": "unknown", "blocking_reasons": ["unknown"]})
        delivery_id = self.delivery.prepare_reply(
            job_id="j1",
            business_message_id="m1",
            recipient=self.email.sender,
            subject="Question",
            body="Prepared.",
            in_reply_to="m1",
            created_by="auto",
        )
        self.store.mark_delivery_sending(delivery_id, 1)
        self.store.clock = lambda: datetime.now() + timedelta(seconds=2)
        self.store.recover_expired()
        detail = client.get("/api/mails/m1", headers=headers).get_json()
        self.assertEqual(detail["delivery_status"], "awaiting_confirmation")
        self.assertEqual(detail["draft_body"], "Prepared.")
        self.delivery.confirm_sent(delivery_id, "admin", "已核实发送记录")
        resolved = client.get("/api/mails/m1", headers=headers).get_json()
        self.assertEqual(resolved["delivery_status"], "replied")
        self.assertEqual(resolved["mail"]["status"], "replied")
        self.smtp.send_message.assert_not_called()

    def bind_claim(self):
        self.claim_job()
        lease = self.store.processing_lease(self.store.get_job("j1"))
        return current_job_lease.set(lease)

    def simulate_takeover(self):
        # 另一进程在旧请求返回前接管任务并保存自己的决策。
        with self.web_db.conn:
            self.web_db.conn.execute("UPDATE mail_jobs SET lease_owner='new-worker' WHERE id='j1'")
            self.web_db.conn.execute(
                "UPDATE processed_emails SET status='draft_ready', draft_text='Latest edit' WHERE message_id='m1'"
            )

    async def test_old_worker_cannot_create_draft_after_losing_lease_while_generating(self):
        self.web_db.set_setting("workflow_mode", "semi_auto")

        def late_reply(*_, **kwargs):
            self.simulate_takeover()
            return "Late reply."

        self.worker.ai.generate_reply_async.side_effect = late_reply
        token = self.bind_claim()
        try:
            with patch.object(self.sender, "save_draft", wraps=self.sender.save_draft) as save:
                with self.assertRaises(JobLeaseLostError):
                    await self.worker.process_job_email_async(self.email, "j1")
                save.assert_not_called()
        finally:
            current_job_lease.reset(token)
        self.assertEqual(self.db.get_email("m1")["draft_text"], "Latest edit")
        self.smtp.login.assert_not_called()

    async def test_expired_processing_context_cannot_write_mail_or_thread_results(self):
        self.db.mark_processed("m1", "Question", self.email.sender)
        token = self.bind_claim()
        self.simulate_takeover()
        try:
            for operation, args in (
                (self.db.mark_processed, ("m1", "Old", self.email.sender)),
                (self.db.update_status, ("m1", "draft_ready", "Late reply.")),
                (self.db.update_status, ("m1", "replied", "Stale confirmation.")),
                (self.db.save_decision_trace, ("m1", {"action": "failed"})),
                (self.db.save_retrieval_trace, ("m1", {"hits": []})),
                (self.db.save_media_manifest, ("m1", [])),
                (self.db.save_multimodal_trace, ("m1", {})),
                (self.db.save_attachment_manifest, ("m1", [])),
                (self.db.save_conversation, (self.email.sender, "m1", "agent", "Late reply.")),
                (self.db.mark_failed, ("m1", "late failure")),
            ):
                with self.subTest(operation=operation.__name__):
                    with self.assertRaises(JobLeaseLostError):
                        await asyncio.to_thread(operation, *args)
        finally:
            current_job_lease.reset(token)
        self.assertEqual(self.db.get_email("m1")["draft_text"], "Latest edit")
        self.assertEqual(self.db.get_email("m1")["status"], "draft_ready")
        self.assertEqual(self.db.get_history_for_sender(self.email.sender), [])
        self.assertFalse(self.db.conn.in_transaction)

    async def test_valid_lease_hands_off_to_delivery_without_losing_sent_audit(self):
        token = self.bind_claim()
        try:
            result = await self.worker.process_job_email_async(self.email, "j1")
        finally:
            current_job_lease.reset(token)
        self.assertEqual(result, JobStatus.SENT)
        self.assertEqual(
            self.db.parse_decision_trace(self.db.get_email("m1"))["action"], "auto_sent"
        )
        self.smtp.send_message.assert_called_once()

    async def test_valid_lease_still_allows_p0_pause_during_smtp_login(self):
        token = self.bind_claim()
        self.smtp.login.side_effect = lambda *_: self.web_db.set_setting(
            "workflow_mode", "semi_auto"
        )
        try:
            result = await self.worker.process_job_email_async(self.email, "j1")
        finally:
            current_job_lease.reset(token)
        self.assertEqual(result, JobStatus.DRAFT_READY)
        self.assertEqual(
            self.db.parse_decision_trace(self.db.get_email("m1"))["action"], "draft_ready"
        )
        self.smtp.send_message.assert_not_called()

    async def test_leased_uncertain_delivery_keeps_the_submitted_decision(self):
        self.smtp.send_message.side_effect = TimeoutError("private-diagnostic")
        token = self.bind_claim()
        try:
            with self.assertRaises(DeliveryUncertainError):
                await self.worker.process_job_email_async(self.email, "j1")
        finally:
            current_job_lease.reset(token)
        self.assert_uncertain_trace()

    def test_delivery_result_cannot_be_attached_to_an_unrelated_job(self):
        self.db.mark_processed("m1", "Question", self.email.sender)
        token = self.bind_claim()
        try:
            with self.assertRaises(JobLeaseLostError):
                self.db.update_status("m1", "replied", "Stale", delivery_id="different-delivery")
            with self.assertRaises(JobLeaseLostError):
                self.db.save_decision_trace(
                    "m1", {"action": "auto_sent"}, delivery_id="different-delivery"
                )
        finally:
            current_job_lease.reset(token)
        row = self.db.get_email("m1")
        self.assertEqual(row["status"], "pending")
        self.assertEqual(self.db.parse_decision_trace(row), {})

    async def test_semi_auto_worker_to_signed_robot_and_no_duplicate_after_restart(self):
        """模拟两个新任务，贯穿处理、落库、独立监控与签名发送，不向外联网。"""
        self.web_db.set_setting("workflow_mode", "semi_auto")
        store = MonitoringStore(self.web_db)
        self.assertTrue(store.enable_mail_notifications())
        self.worker.ai.analyze_intent_async.side_effect = [
            IntentResult("网络连接", "neutral", "low", "No link", [], False),
            IntentResult("业务问题", "neutral", "low", "Price", [], True),
        ]
        messages = {
            b"first": self.email,
            b"second": ParsedEmail("m2", "Price list", "other@example.org", "", "Offer", "", ""),
        }
        for uid, (raw, message) in enumerate(messages.items(), 1):
            self.store.record_discovery(
                job_id=f"j{uid}",
                account=self.sender.account,
                folder="INBOX",
                uid_validity="1",
                imap_uid=uid,
                message_id=message.message_id,
                raw_path=raw.decode(),
                raw_sha256=hashlib.sha256(raw).hexdigest(),
            )
        queue = MailJobWorker(
            self.store,
            SimpleNamespace(read=lambda path: path.encode()),
            parse_raw_email=messages.__getitem__,
            max_concurrent=1,
        )
        jobs = await queue.run_available(self.worker.process_job_email_async)
        self.assertCountEqual(
            [job.status for job in jobs], [JobStatus.DRAFT_READY, JobStatus.ESCALATED]
        )
        self.smtp.send_message.assert_not_called()
        sent = []

        def capture(request):
            sent.append(request)
            return httpx.Response(200, json={"errcode": 0})

        with httpx.Client(transport=httpx.MockTransport(capture)) as client:
            notifier = DingTalkNotifier(
                "https://oapi.dingtalk.com/robot/send?access_token=offline",
                "fake",
                client=client,
            )
            for expected in [1, 0]:
                monitor = MonitoringService(
                    Mock(evaluate_and_persist=Mock(return_value=[])),
                    MonitoringStore(self.web_db),
                    notifier,
                )
                self.assertEqual(monitor.run_once()["sent"], expected)
        self.assertEqual(len(sent), 1)
        self.assertIn("sign", sent[0].url.params)
        body = sent[0].content.decode("utf-8")
        for fragment in ("新邮件 2 封", "待审核 1 封", "转人工 1 封"):
            self.assertIn(fragment, body)
        for private in ("example.org", "Price list", "Offer", "No link", "Link down"):
            self.assertNotIn(private, body)

    async def test_worker_drives_real_processing_and_ledger_for_two_independent_messages(self):
        messages = {
            b"first": self.email,
            b"second": ParsedEmail(
                "m2", "Another link down", "second@example.org", "", "No link", "", ""
            ),
        }
        for uid, (raw, message) in enumerate(messages.items(), 1):
            self.store.record_discovery(
                job_id=f"j{uid}",
                account=self.sender.account,
                folder="INBOX",
                uid_validity="1",
                imap_uid=uid,
                message_id=message.message_id,
                raw_path=raw.decode(),
                raw_sha256=hashlib.sha256(raw).hexdigest(),
            )
        queue = MailJobWorker(
            self.store,
            SimpleNamespace(read=lambda path: path.encode()),
            parse_raw_email=messages.__getitem__,
            max_concurrent=2,
        )
        results = await queue.run_available(self.worker.process_job_email_async)
        self.assertEqual([r.status for r in results], [JobStatus.SENT, JobStatus.SENT])
        self.assertEqual(self.smtp.send_message.call_count, 2)
        for message in messages.values():
            mail = self.db.get_email(message.message_id)
            self.assertEqual(mail["status"], "replied")
            self.assertEqual(self.db.parse_decision_trace(mail)["action"], "auto_sent")
        self.assertIsNone(current_job_lease.get())
        self.assertEqual(await queue.run_available(self.worker.process_job_email_async), [])
        self.assertEqual(self.smtp.send_message.call_count, 2)
