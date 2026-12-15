"""用独立数据库连接模拟 Web 与常驻收件进程，SMTP 只使用测试替身。"""

import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.delivery_service import DeliveryService
from email_agent.application.email_service import EmailAgent
from email_agent.application.review_service import ReviewService
from email_agent.domain.mail_jobs import JobStatus
from email_agent.domain.models import IntentResult, KnowledgeHit, ParsedEmail
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.mail_sender import MailSender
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
        web = SimpleNamespace(db=self.web_db, mode="full_auto", delivery=self.delivery)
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
