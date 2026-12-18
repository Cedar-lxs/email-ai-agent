"""用临时账本模拟进程在 SMTP 提交前退出，测试全程不连接邮箱。"""

import asyncio
import hashlib
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.delivery_service import DeliveryService
from email_agent.application.mail_worker import MailJobWorker
from email_agent.application.review_service import ReviewService
from email_agent.domain.mail_jobs import DeliveryCancelledError
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.mail_sender import MailSender


class PreparedRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = EmailDB(str(Path(temp.name) / "test.db"))
        self.addCleanup(self.db.conn.close)
        self.now = datetime(2026, 1, 17, 10)
        self.store = MailJobStore(self.db, clock=lambda: self.now)
        self.sender = Mock(spec=MailSender)
        self.sender.account = "support@example.test"
        self.delivery = DeliveryService(self.store, self.sender)
        self.message_id = "original@example.test"
        self.db.mark_processed(self.message_id, "Question", "customer@example.test")

    def prepare(self, *, actor="auto", job_id="job", body="Prepared reply"):
        return self.delivery.prepare_reply(
            job_id=job_id,
            business_message_id=self.message_id,
            recipient="customer@example.test",
            subject="Question",
            body=body,
            in_reply_to=self.message_id,
            created_by=actor,
        )

    def discover(self):
        self.store.record_discovery(
            job_id="job",
            account=self.sender.account,
            folder="INBOX",
            uid_validity="5",
            imap_uid=42,
            message_id=self.message_id,
            raw_path="never-read.eml",
            raw_sha256=hashlib.sha256(b"test").hexdigest(),
        )

    def claim(self):
        self.discover()
        self.store.claim_next("worker", lease_seconds=10)

    def test_expiry_during_login_stops_smtp_before_next_recovery_pass(self):
        self.claim()
        delivery_id = self.prepare()
        sender = MailSender("smtp.test", 465, self.sender.account, "test")

        def slow_login(*_):
            self.now += timedelta(seconds=601)

        with patch("email_agent.infrastructure.mail_sender.smtplib.SMTP_SSL") as factory:
            smtp = factory.return_value
            smtp.login.side_effect = slow_login
            with self.assertRaises(DeliveryCancelledError):
                DeliveryService(self.store, sender).send_prepared(delivery_id)
            smtp.send_message.assert_not_called()
        self.assertEqual(self.store.get_delivery(delivery_id)["status"], "cancelled")
        self.assertEqual(self.store.get_job("job")["status"], "draft_ready")

    def _run_worker_during_recovery(self, *, login_fails):
        self.discover()
        sender = MailSender("smtp.test", 465, self.sender.account, "test")
        worker = MailJobWorker(
            self.store,
            SimpleNamespace(read=lambda _: b"test"),
            parse_raw_email=lambda _: SimpleNamespace(),
        )

        async def process(message, job_id):
            delivery_id = self.prepare(job_id=job_id)
            DeliveryService(self.store, sender).send_prepared(delivery_id)
            self.fail("已撤销的投递必须中止旧处理流程")

        def recover_during_login(*_):
            self.now += timedelta(seconds=601)
            self.assertEqual(self.store.recover_expired(), ["job"])
            if login_fails:
                raise TimeoutError("登录超时")

        with (
            patch("email_agent.infrastructure.mail_sender.smtplib.SMTP_SSL") as factory,
            patch.object(self.store, "fail_job", wraps=self.store.fail_job) as fail_job,
        ):
            smtp = factory.return_value
            smtp.login.side_effect = recover_during_login
            results = asyncio.run(worker.run_available(process))
            smtp.send_message.assert_not_called()
            fail_job.assert_not_called()
        self.assertEqual(results[0].status, "draft_ready")
        self.assertEqual(self.store.get_job("job")["status"], "draft_ready")

    def test_previous_worker_cannot_send_after_concurrent_recovery(self):
        self._run_worker_during_recovery(login_fails=False)

    def test_login_error_after_concurrent_recovery_does_not_requeue_draft(self):
        self._run_worker_during_recovery(login_fails=True)

    def test_preparation_gets_its_own_lease_and_recovers_only_once(self):
        self.store = MailJobStore(self.db, clock=lambda: self.now, prepared_lease_seconds=30)
        self.delivery = DeliveryService(self.store, self.sender)
        self.claim()
        self.now += timedelta(seconds=9)
        delivery_id = self.prepare()
        deadline = self.store.timestamp(self.now + timedelta(seconds=30))
        self.assertEqual(self.store.get_delivery(delivery_id)["lease_expires_at"], deadline)
        self.assertEqual(self.store.get_job("job")["lease_expires_at"], deadline)

        self.now += timedelta(seconds=29)
        self.assertEqual(self.store.recover_expired(), [])
        self.assertEqual(self.store.get_delivery(delivery_id)["status"], "prepared")
        self.now += timedelta(seconds=1)
        self.assertEqual(self.store.recover_expired(), ["job"])
        self.assertEqual(self.store.recover_expired(), [])
        self.assertEqual(self.store.get_delivery(delivery_id)["status"], "cancelled")
        job = self.store.get_job("job")
        self.assertEqual(job["status"], "draft_ready")
        self.assertIsNone(job["lease_owner"])
        self.assertIsNone(job["lease_expires_at"])
        self.assertIsNone(self.store.claim_next("worker", 30))
        mail = self.db.get_email(self.message_id)
        self.assertEqual(mail["status"], "draft_ready")
        self.assertEqual(ReviewService.draft_body(mail), "Prepared reply")
        event = self.store.get_events("job")[-1]
        self.assertEqual(event["delivery_id"], delivery_id)
        self.assertEqual(event["event_type"], "prepared_expired")
        self.assertIsNone(self.store.get_active_delivery_for_message(self.message_id))
        with self.assertRaises(ValueError):
            self.delivery.send_prepared(delivery_id)
        self.sender.deliver_message.assert_not_called()

    def test_old_record_uses_preparation_time_not_expired_processing_lease(self):
        self.claim()
        delivery_id = self.prepare()
        with self.db.conn:
            self.db.conn.execute("UPDATE outbound_deliveries SET lease_expires_at=NULL")
            self.db.conn.execute(
                "UPDATE mail_jobs SET lease_expires_at=?", (self.store.timestamp(self.now),)
            )
        self.now += timedelta(seconds=599)
        self.assertEqual(self.store.recover_expired(), [])
        self.now += timedelta(seconds=1)
        self.assertEqual(self.store.recover_expired(), ["job"])
        self.assertEqual(self.store.get_delivery(delivery_id)["status"], "cancelled")

    def test_interrupted_safe_failure_restores_latest_reply_and_keeps_failure_evidence(self):
        self.claim()
        previous = self.prepare(body="Earlier reply")
        self.store.fail_delivery_safely(previous, "login timed out")
        self.store.restore_draft_after_safe_failure("job", "agent", "登录失败")
        # 两次准备的时间相同，仍需选择后来写入的投递记录。
        latest = self.prepare(actor="agent", body="Later reply")
        self.store.fail_delivery_safely(latest, "login rejected")
        evidence = dict(self.store.get_delivery(latest))
        events = [dict(event) for event in self.store.get_events("job")]

        self.now += timedelta(seconds=599)
        self.assertEqual(self.store.recover_expired(), [])
        self.now += timedelta(seconds=1)
        self.assertEqual(self.store.recover_expired(), ["job"])
        self.assertEqual(self.store.recover_expired(), [])
        self.assertEqual(self.store.get_job("job")["status"], "draft_ready")
        self.assertIsNone(self.store.claim_next("worker", 30))
        self.assertEqual(self.db.get_email(self.message_id)["draft_text"], "Later reply")
        self.assertEqual(dict(self.store.get_delivery(latest)), evidence)
        self.assertEqual(self.store.get_delivery(previous)["status"], "failed_safe")
        after = [dict(event) for event in self.store.get_events("job")]
        self.assertEqual(after[:-1], events)
        self.assertEqual(after[-1]["delivery_id"], latest)
        self.assertEqual(after[-1]["event_type"], "failed_safe_recovered")
        self.assertEqual(after[-1]["to_status"], "draft_ready")

    def test_legacy_safe_failure_waits_for_grace_period_and_preserves_manual_draft(self):
        self.db.update_status(self.message_id, "draft_ready", "Edited reply", "edited.txt")
        job = self.store.ensure_review_job(self.message_id, self.sender.account, "admin")
        delivery_id = self.prepare(actor="admin", job_id=job["id"])
        with self.db.conn:
            self.db.conn.execute("UPDATE mail_jobs SET lease_expires_at=NULL")
        self.now += timedelta(seconds=601)
        self.store.fail_delivery_safely(delivery_id, "login timeout")
        self.assertEqual(self.store.recover_expired(), [])
        self.now += timedelta(seconds=601)
        self.assertEqual(self.store.recover_expired(), [job["id"]])
        mail = self.db.get_email(self.message_id)
        self.assertEqual(mail["draft_text"], "Edited reply")
        self.assertEqual(mail["draft_path"], "edited.txt")
        self.assertIsNone(self.store.claim_next("worker", 30))

    def test_safe_failure_with_deleted_mail_becomes_visible_without_resending(self):
        self.claim()
        delivery_id = self.prepare()
        self.store.fail_delivery_safely(delivery_id, "login timeout")
        self.db.delete_emails([self.message_id])
        self.now += timedelta(days=1)
        self.assertEqual(self.store.recover_expired(), ["job"])
        self.assertEqual(self.store.get_delivery(delivery_id)["status"], "failed_safe")
        self.assertEqual(self.store.get_job("job")["status"], "dead_letter")
        self.assertIsNone(self.db.get_email(self.message_id))
        self.assertIsNone(self.store.claim_next("worker", 30))

    def test_safe_failure_with_scheduled_retry_is_left_to_the_worker(self):
        self.claim()
        self.store.fail_delivery_safely(self.prepare(), "login timeout")
        self.store.fail_job("job", "login timeout", max_attempts=3, retry_delays=[60])
        self.now += timedelta(days=1)
        self.assertEqual(self.store.recover_expired(), [])
        self.assertEqual(self.store.get_job("job")["status"], "retry_wait")
        self.assertEqual(self.store.claim_next("worker", 30)["id"], "job")

    def test_safe_failure_cannot_override_a_later_uncertain_or_accepted_delivery(self):
        self.claim()
        self.store.fail_delivery_safely(self.prepare(), "login timeout")
        later = self.prepare(job_id=None)
        self.store.mark_delivery_sending(later, 30)
        self.store.mark_delivery_uncertain(later, "connection lost")
        self.now += timedelta(days=1)
        self.assertEqual(self.store.recover_expired(), [])
        self.assertEqual(self.store.get_delivery(later)["status"], "uncertain")
        self.assertEqual(self.db.get_email(self.message_id)["status"], "pending")
        self.store.accept_delivery(later, "accepted")
        self.assertEqual(self.store.recover_expired(), [])
        self.assertEqual(self.store.get_delivery(later)["status"], "accepted")
        self.assertEqual(self.db.get_email(self.message_id)["status"], "replied")

    def test_inconsistent_failed_safe_with_smtp_start_time_is_never_reopened(self):
        self.claim()
        self.store.fail_delivery_safely(self.prepare(), "login timeout")
        with self.db.conn:
            self.db.conn.execute("UPDATE outbound_deliveries SET started_at=created_at")
        self.now += timedelta(days=1)
        self.assertEqual(self.store.recover_expired(), [])
        self.assertEqual(self.db.get_email(self.message_id)["status"], "pending")

    def test_manual_approval_recovers_existing_draft_without_original_mail_file(self):
        self.db.update_status(self.message_id, "draft_ready", "Edited reply", "edited.txt")
        job = self.store.ensure_review_job(self.message_id, self.sender.account, "admin")
        self.assertFalse(job["raw_path"])
        delivery_id = self.prepare(actor="admin", job_id=job["id"])
        self.now += timedelta(days=1)
        self.assertEqual(self.store.recover_expired(), [job["id"]])
        self.assertEqual(self.store.get_delivery(delivery_id)["status"], "cancelled")
        self.assertEqual(self.store.get_job(job["id"])["status"], "draft_ready")
        self.assertIsNone(self.store.claim_next("worker", 30))
        mail = self.db.get_email(self.message_id)
        self.assertEqual(mail["draft_text"], "Edited reply")
        self.assertEqual(mail["draft_path"], "edited.txt")
        self.prepare(actor="admin", job_id=job["id"])
        self.sender.deliver_message.assert_not_called()

    def test_legacy_preparation_without_job_releases_the_duplicate_guard(self):
        delivery_id = self.prepare(job_id=None)
        with self.db.conn:
            self.db.conn.execute("UPDATE outbound_deliveries SET lease_expires_at=NULL")
        self.now += timedelta(days=1)
        self.store.recover_expired()
        self.assertEqual(self.store.get_delivery(delivery_id)["status"], "cancelled")
        self.assertIsNone(self.store.get_active_delivery_for_message(self.message_id))
        self.assertEqual(self.db.get_email(self.message_id)["status"], "draft_ready")

    def test_stalled_authorized_resend_needs_another_review(self):
        self.claim()
        original = self.prepare()
        self.store.mark_delivery_sending(original, 5)
        self.now += timedelta(seconds=6)
        self.store.recover_expired()
        self.now += timedelta(days=1)
        self.assertEqual(self.store.recover_expired(), [])
        self.assertEqual(self.store.get_delivery(original)["status"], "uncertain")
        replacement = self.store.replace_uncertain_delivery(
            original, email_message_id="replacement@example.test", actor="admin", reason="已核对"
        )
        self.assertIsNotNone(self.store.get_delivery(replacement)["lease_expires_at"])
        self.now += timedelta(days=1)
        self.assertEqual(self.store.recover_expired(), ["job"])
        self.assertEqual(self.store.get_delivery(original)["status"], "cancelled")
        self.assertEqual(self.store.get_delivery(replacement)["status"], "cancelled")
        self.assertEqual(self.store.get_job("job")["status"], "draft_ready")
        self.assertIsNone(self.store.claim_next("worker", 30))
        self.sender.deliver_message.assert_not_called()

    def test_deleted_message_is_not_restored_or_automatically_requeued(self):
        self.claim()
        delivery_id = self.prepare()
        self.db.delete_emails([self.message_id])
        self.now += timedelta(days=1)
        self.assertEqual(self.store.recover_expired(), ["job"])
        self.assertIsNone(self.db.get_email(self.message_id))
        self.assertEqual(self.store.get_delivery(delivery_id)["status"], "cancelled")
        self.assertEqual(self.store.get_job("job")["status"], "dead_letter")
        self.assertIsNone(self.store.claim_next("worker", 30))

    def test_recovery_rolls_back_if_the_audit_event_fails(self):
        self.claim()
        delivery_id = self.prepare()
        self.now += timedelta(days=1)
        with patch.object(self.store, "_append_event", side_effect=RuntimeError("audit")):
            with self.assertRaisesRegex(RuntimeError, "audit"):
                self.store.recover_expired()
        self.assertEqual(self.store.get_delivery(delivery_id)["status"], "prepared")
        self.assertEqual(self.store.get_job("job")["status"], "send_prepared")
        self.assertEqual(self.db.get_email(self.message_id)["status"], "pending")
