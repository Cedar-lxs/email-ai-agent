"""以假 SMTP 和独立数据库连接复现两个审核窗口的交错操作。"""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.delivery_service import DeliveryService
from email_agent.application.review_service import ReviewService
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.mail_sender import MailSender, SmtpDeliveryResult, SmtpOutcome
from email_agent.web.app import create_app


class ReviewAtomicTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.db = EmailDB(str(root / "review.db"))
        self.addCleanup(self.db.conn.close)
        other_db = EmailDB(self.db.db_path)
        self.addCleanup(other_db.conn.close)
        self.sender = MailSender("smtp.test", 465, "agent@example.org", "unused")
        self.sent = []

        def submit(message, timeout, before_send):
            before_send()
            self.sent.append(message.get_payload(decode=True).decode("utf-8"))
            return SmtpDeliveryResult(SmtpOutcome.ACCEPTED)

        self.sender.deliver_message = submit
        self.store = MailJobStore(self.db)
        self.delivery = DeliveryService(self.store, self.sender)
        self.review = ReviewService(self.db, self.delivery, root)
        self.second = ReviewService(
            other_db, DeliveryService(MailJobStore(other_db), self.sender), root
        )
        customer = "user@example.org"
        self.db.mark_processed("m", "Link down", customer, status="draft_ready")
        path = self.sender.save_draft(customer, "Link down", "Original", str(root), "m")
        self.db.update_status("m", "draft_ready", "Original", path)

    def web(self):
        agent = SimpleNamespace(db=self.db, sender=self.sender, mail_jobs=self.store)
        client = create_app(agent, self.review, testing=True).test_client()
        password = "Mock-Review!2026"
        setup = client.post(
            "/api/auth/setup",
            json={"username": "reviewer", "password": password, "confirm_password": password},
        )
        self.assertEqual(setup.status_code, 201)
        client.environ_base["HTTP_X_CSRF_TOKEN"] = setup.get_json()["csrf_token"]
        return client

    def test_embedded_separators_preserved_in_legacy_file_and_approved_snapshot(self):
        body = "Step 1\n---\nImportant warning\n---\nTechnical Support"
        path = self.review.edit("m", body)
        self.assertEqual(MailSender.read_draft_body(Path(path)), body)
        self.review.approve("m", body=body)
        self.assertEqual(self.sent, [body])
        self.assertEqual(self.store.get_active_delivery_for_message("m")["body"], body)

    def test_rejection_committed_before_preparation_prevents_submission(self):
        prepare = self.delivery.prepare_reply

        def reject_first(**kwargs):
            self.second.reject("m", "Needs review")
            return prepare(**kwargs)

        with patch.object(self.delivery, "prepare_reply", side_effect=reject_first):
            with self.assertRaises(ValueError):
                self.review.approve("m", body="Approved")
        self.assertEqual(self.sent, [])
        self.assertIsNone(self.store.get_active_delivery_for_message("m"))
        self.assertEqual(self.db.get_email("m")["status"], "rejected")

    def test_competing_edit_before_preparation_invalidates_snapshot(self):
        prepare = self.delivery.prepare_reply

        def edit_first(**kwargs):
            self.second.edit("m", "New content")
            return prepare(**kwargs)

        with patch.object(self.delivery, "prepare_reply", side_effect=edit_first):
            with self.assertRaises(ValueError):
                self.review.approve("m", body="Stale content")
        self.assertEqual(self.sent, [])
        self.assertEqual(self.db.get_email("m")["draft_text"], "New content")

    def test_prepared_and_sending_block_all_mutations_and_show_frozen_body(self):
        client = self.web()
        job = self.store.ensure_review_job("m", self.sender.account, "reviewer")
        delivery_id = self.delivery.prepare_reply(
            job_id=job["id"],
            business_message_id="m",
            recipient="user@example.org",
            subject="Link down",
            body="Frozen snapshot",
            in_reply_to="m",
            created_by="reviewer",
        )
        for stage in ("prepared", "sending", "awaiting_confirmation", "replied"):
            if stage == "sending":
                self.store.mark_delivery_sending(delivery_id, lease_seconds=60)
            elif stage == "awaiting_confirmation":
                self.store.mark_delivery_uncertain(delivery_id)
            elif stage == "replied":
                self.delivery.confirm_sent(delivery_id, "reviewer", "Confirmed by provider")
            detail = client.get("/api/mails/m").get_json()
            self.assertEqual(detail["delivery_status"], stage)
            self.assertEqual(detail["draft_body"], "Frozen snapshot")
            for route in ("m/save", "m/reject", "m/approve", "delete"):
                response = client.post(
                    f"/api/mails/{route}",
                    json={"message_ids": ["m"], "reason": "No", "body": "Other"},
                )
                self.assertEqual(response.status_code, 409, (stage, route, response.get_json()))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.db.get_email("m")["draft_text"], "Frozen snapshot")

    def test_web_stale_page_cannot_replace_newer_draft(self):
        client = self.web()
        first = client.get("/api/mails/m").get_json()
        self.assertTrue(first.get("draft_version"))
        version = first["draft_version"]
        saved = client.post("/api/mails/m/save", json={"body": "Fresh", "draft_version": version})
        self.assertEqual(saved.status_code, 200)
        current = saved.get_json()["draft_version"]
        self.assertNotEqual(version, current)
        self.assertEqual(current, client.get("/api/mails/m").get_json()["draft_version"])
        for route in ("m/save", "m/reject", "m/approve", "delete"):
            response = client.post(
                f"/api/mails/{route}",
                json={
                    "message_ids": ["m"],
                    "reason": "No",
                    "body": "Old",
                    "draft_version": version,
                },
            )
            self.assertEqual(response.status_code, 409, (route, response.get_json()))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.review.draft_body(self.db.get_email("m")), "Fresh")
        result = client.post("/api/mails/m/approve", json={"draft_version": current})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.sent, ["Fresh"])

    def test_ensure_review_job_rejects_another_account(self):
        self.store.ensure_review_job("m", "old@example.org", "reviewer")
        with self.assertRaises(ValueError):
            self.store.ensure_review_job("m", self.sender.account, "reviewer")

    def test_invalid_approval_payload_never_sends_previous_body(self):
        client = self.web()
        for payload in ('{"body":', "[]", "null", '{"body":null}', '{"draft_version":null}'):
            response = client.post(
                "/api/mails/m/approve", data=payload, content_type="application/json"
            )
            self.assertEqual(response.status_code, 400, payload)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.db.get_email("m")["status"], "draft_ready")

    def test_current_version_cannot_authorize_a_different_body_without_an_edit(self):
        job = self.store.ensure_review_job("m", self.sender.account, "reviewer")
        _, _, version = self.review.review_snapshot(self.db.get_email("m"))
        with self.assertRaises(ValueError):
            self.delivery.prepare_reply(
                job_id=job["id"],
                business_message_id="m",
                recipient="user@example.org",
                subject="Link down",
                body="Wrong body",
                in_reply_to="m",
                created_by="reviewer",
                review_version=version,
            )
        self.assertIsNone(self.store.get_active_delivery_for_message("m"))
        self.assertEqual(self.store.get_job(job["id"])["status"], "draft_ready")


if __name__ == "__main__":
    unittest.main()
