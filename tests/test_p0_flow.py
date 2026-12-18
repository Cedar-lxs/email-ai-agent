"""模拟邮箱、临时 SQLite 和原文文件，覆盖入队、交接与投递边界。"""

import imaplib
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
from email_agent.application.mail_ingestion import MailIngestionService
from email_agent.application.mail_worker import MailJobWorker
from email_agent.application.review_service import ReviewService
from email_agent.domain.mail_jobs import JobStatus
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.mail_fetcher import MailFetcher
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.mail_sender import MailSender, SmtpDeliveryResult, SmtpOutcome
from email_agent.infrastructure.raw_mail_spool import RawMailSpool
from email_agent.web.app import create_app

ACCOUNT = "agent@example.org"
CUSTOMER = "alice@example.org"


def raw(uid, sender=CUSTOMER, extra=""):
    return (
        f"From: {sender}\r\nSubject: Port {uid}\r\nMessage-ID: <m{uid}@test>\r\n{extra}\r\nNo link."
    ).encode()


class Inbox:
    def __init__(self, *uids):
        self.uids = list(uids)
        self.fail_fetch = set()
        self.fail_seen = set()
        self.seen = []
        self.fetched = []

    async def connect_async(self):
        pass

    async def disconnect_async(self):
        pass

    def select_folder(self, folder):
        return "7"

    def search_uids(self, after, since_date=None):
        return [uid for uid in self.uids if uid > after]

    def fetch_uid(self, uid):
        self.fetched.append(uid)
        if uid in self.fail_fetch:
            raise RuntimeError("single UID failure")
        return raw(uid)

    def mark_uid_seen(self, uid):
        self.seen.append(uid)
        if uid in self.fail_seen:
            raise RuntimeError("store failed")


class MailFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = EmailDB(str(self.root / "db"))
        self.addCleanup(self.db.conn.close)
        self.now = datetime(2026, 12, 17, 10)
        self.store = MailJobStore(self.db, clock=lambda: self.now)
        self.spool = RawMailSpool(self.root / "inbox")
        self.fetcher = Inbox(41, 42)
        a = self.agent = EmailAgent.__new__(EmailAgent)
        a.mail_account = ACCOUNT
        a.web_search_config = {}
        a.mode = "semi_auto"
        a.logger = Mock()
        a.config = {"mail": {"account": ACCOUNT}, "workflow": {"mode": "semi_auto"}}
        a.mail_jobs, a.db, a.raw_spool = self.store, self.db, self.spool
        a.spool_retention_days = 30
        a.ingestion = MailIngestionService(self.store, self.spool, ACCOUNT, clock=lambda: self.now)
        a._fetcher = Mock(return_value=self.fetcher)
        parser = MailFetcher("imap.test", 993, ACCOUNT, "test").parse_raw_email
        a.worker = MailJobWorker(self.store, self.spool, parse_raw_email=parser, max_attempts=1)
        a.sender = MailSender("test", 465, ACCOUNT, "test")
        a.sender.deliver_message = Mock(side_effect=AssertionError("no SMTP"))
        a.delivery = DeliveryService(self.store, a.sender)
        a.review = ReviewService(self.db, a.delivery, self.root / "drafts")

    def discover(self, uid, *, address=CUSTOMER, account=ACCOUNT, folder="INBOX", extra=""):
        f = self.spool.store(str(uid), raw(uid, address, extra))
        row, _ = self.store.record_discovery(
            job_id=str(uid),
            account=account,
            folder=folder,
            uid_validity="7",
            imap_uid=uid,
            message_id=f"m{uid}@test",
            raw_path=f.path,
            raw_sha256=f.sha256,
        )
        return row

    async def test_durable_gap_does_not_block_42_and_retries_after_restart(self):
        self.fetcher.fail_fetch.add(41)
        self.agent.ingestion.batch_size = 1
        self.agent.ingestion.ingest(self.fetcher)
        restarted = MailIngestionService(
            MailJobStore(self.db, clock=lambda: self.now), self.spool, ACCOUNT, batch_size=1
        )
        restarted.ingest(self.fetcher)
        self.assertEqual(len(self.store.find_jobs_by_message_id("m42@test")), 1)
        self.assertEqual(self.store.get_cursor(ACCOUNT, "INBOX").last_scanned_uid, 42)
        self.now += timedelta(minutes=6)
        self.fetcher.fail_fetch.clear()
        restarted.ingest(self.fetcher)
        restarted.ingest(self.fetcher)
        self.assertEqual(self.store.count_jobs(), 2)
        self.assertEqual(self.fetcher.fetched, [41, 42, 41])
        self.assertEqual(self.store.get_cursor(ACCOUNT, "INBOX").last_scanned_uid, 42)

    async def test_seen_failure_does_not_block_next_uid_and_retries_with_backoff(self):
        self.fetcher.fail_seen.add(41)
        self.agent.process_job_email_async = AsyncMock(return_value=JobStatus.DRAFT_READY)
        await self.agent.run_once_async()
        self.assertEqual(self.fetcher.seen, [41, 42])
        await self.agent.run_once_async()
        self.assertEqual(self.fetcher.seen, [41, 42])
        self.now += timedelta(minutes=6)
        self.fetcher.fail_seen.clear()
        await self.agent.run_once_async()
        self.assertEqual(self.fetcher.seen, [41, 42, 41])

    async def test_other_account_or_folder_never_runs_or_marks_seen(self):
        self.discover(91, account="other@example.org")
        self.discover(92, folder="Archive")
        self.fetcher.uids = [95]
        self.agent.process_job_email_async = AsyncMock(return_value=JobStatus.DRAFT_READY)
        await self.agent.run_once_async()
        self.assertEqual(self.fetcher.seen, [95])
        for uid in (91, 92):
            self.assertEqual(self.store.get_job(str(uid))["status"], "pending")
        with self.store._connect() as c:
            c.execute("UPDATE mail_jobs SET status='sent' WHERE id IN ('91','92')")
        await self.agent.run_once_async()
        self.assertEqual(self.fetcher.seen, [95])

    def test_runtime_binding_refuses_reuse_by_another_account(self):
        self.store.bind_mailbox(ACCOUNT, self.spool)
        other = MailJobStore(self.db)
        with self.assertRaisesRegex(ValueError, "运行目录"):
            other.bind_mailbox("other@example.org", self.spool)

    def test_foreign_job_cannot_prepare_delivery(self):
        j = self.discover(11, account="other@example.org")
        self.store.claim_next("w", 60)
        with self.assertRaisesRegex(ValueError, "邮箱"):
            self.agent.delivery.prepare_reply(
                job_id=j["id"],
                business_message_id=j["message_id"],
                recipient=CUSTOMER,
                subject="subject",
                body="answer",
                in_reply_to=j["message_id"],
                created_by="auto",
            )
        self.assertIsNone(self.store.get_active_delivery_for_message(j["message_id"]))

    async def test_intent_failure_keeps_ticket_visible_before_transfer(self):
        self.fetcher.uids = [41]
        self.agent._retry_async = AsyncMock(side_effect=TimeoutError())
        [job] = await self.agent.run_once_async()
        self.assertEqual(job.status, JobStatus.DEAD_LETTER)
        self.assertIsNotNone(self.db.get_email("m41@test"))
        self.assertEqual(self.db.get_email("m41@test")["original_body"], "No link.")
        self.assertEqual(self.fetcher.seen, [])
        self.store.escalate_job(job.job_id, "staff", "check manually")
        self.assertEqual(self.db.count_emails("escalated"), 1)

    async def test_parse_failure_transfer_preserves_downloadable_original(self):
        self.fetcher.uids = [41]
        self.agent.worker.parse_raw_email = Mock(side_effect=ValueError("invalid MIME"))
        [job] = await self.agent.run_once_async()
        self.store.escalate_job(job.job_id, "staff", "check manually")
        self.assertEqual(self.db.count_emails("escalated"), 1)
        self.now += timedelta(days=32)
        self.agent._cleanup_expired_spool()
        self.assertTrue(self.store.get_job(job.job_id)["raw_path"])
        self.store.bind_mailbox(ACCOUNT, self.spool)
        client = create_app(self.agent, self.agent.review, testing=True).test_client()
        url = "/api/mails/m41@test/original"
        self.assertEqual(client.get(url).status_code, 401)
        password = "Example-Web!123"
        client.post(
            "/api/auth/setup",
            json=dict(username="operator", password=password, confirm_password=password),
        )
        self.assertTrue(client.get("/api/mails/m41@test").get_json()["original_available"])
        result = client.get(url)
        self.assertEqual(result.data, raw(41))
        self.assertIn("attachment", result.headers["Content-Disposition"])

    async def test_conflicting_reply_address_goes_to_human_before_ai(self):
        self.discover(12, extra="Reply-To: other@example.org\r\n")
        self.agent.ai = SimpleNamespace(analyze_intent_async=AsyncMock())
        self.agent._retry_async = AsyncMock(side_effect=AssertionError("no AI"))
        [job] = await self.agent.worker.run_available(self.agent.process_job_email_async)
        self.assertEqual(job.status, JobStatus.ESCALATED)
        self.agent._retry_async.assert_not_awaited()

    def test_historical_draft_must_match_original_header(self):
        self.discover(13, address='"wrong@example.org" <alice@example.org>')
        self.db.mark_processed("m13@test", "Question", "wrong@example.org", status="draft_ready")
        self.store.bind_mailbox(ACCOUNT, self.spool)
        with self.assertRaisesRegex(ValueError, "原始邮件"):
            self.agent.review.approve("m13@test", body="Check port")
        self.agent.sender.deliver_message.assert_not_called()

    async def test_transport_failure_reconnects_without_freezing_later_mail(self):
        self.agent.process_job_email_async = AsyncMock(return_value=JobStatus.DRAFT_READY)

        def fetch(uid):
            if uid == 41:
                raise TimeoutError()
            return raw(uid)

        self.fetcher.fetch_uid = fetch
        await self.agent.run_once_async()
        await self.agent.run_once_async()
        self.assertEqual(self.fetcher.seen, [42])
        self.fetcher.fetch_uid = raw
        self.now += timedelta(minutes=6)
        await self.agent.run_once_async()
        self.assertEqual(self.fetcher.seen, [42, 41])

    def test_imap_bad_store_retries_parenthesized_flags_only_once(self):
        client = MailFetcher("imap.test", 993, ACCOUNT, "test")
        client._conn = Mock()
        client._conn.uid.side_effect = [
            imaplib.IMAP4.error("UID command error: BAD Invalid command"),
            ("OK", []),
        ]
        client.mark_uid_seen(41)
        self.assertEqual(client._conn.uid.call_count, 2)
        client._conn.uid.assert_called_with("STORE", "41", "+FLAGS.SILENT", r"(\Seen)")

    async def test_seen_timeout_releases_the_next_uid_for_next_poll(self):
        self.agent.process_job_email_async = AsyncMock(return_value=JobStatus.DRAFT_READY)

        def mark(uid):
            self.fetcher.seen.append(uid)
            if uid == 41:
                raise TimeoutError()

        self.fetcher.mark_uid_seen = mark
        await self.agent.run_once_async()
        await self.agent.run_once_async()
        self.assertEqual(self.fetcher.seen, [41, 42])

    def test_new_mailbox_generation_does_not_retry_old_uid(self):
        self.fetcher.fail_fetch.add(41)
        self.agent.ingestion.ingest(self.fetcher)
        self.fetcher.uids = [1]
        self.fetcher.select_folder = lambda folder: "8"
        self.now += timedelta(minutes=6)
        self.agent.ingestion.ingest(self.fetcher)
        self.assertEqual(self.fetcher.fetched, [41, 42, 1])

    def test_approval_rechecks_the_spooled_original_and_preserves_unsent_mail(self):
        self.store.bind_mailbox(ACCOUNT, self.spool)
        j = self.discover(18, address='"old@example.org" <alice@example.org>')
        self.store.claim_next("worker", 60)
        self.store.complete_job(j["id"], "draft_ready", actor="worker")
        self.db.mark_processed("m18@test", "Port 18", CUSTOMER, status="draft_ready")
        self.now += timedelta(days=32)
        self.agent._cleanup_expired_spool()
        file = self.spool.root / j["raw_path"]
        original = file.read_bytes()
        file.write_bytes(b"invalid")
        with self.assertRaisesRegex(ValueError, "校验失败"):
            self.agent.review.approve("m18@test", body="Step 1")
        self.agent.sender.deliver_message.assert_not_called()
        file.write_bytes(original)

        def accept(message, timeout, before_send):
            before_send()
            self.assertEqual(message["To"], CUSTOMER)
            self.assertEqual(message.get_payload(decode=True).decode(), "Step 1\n---\nStep 2")
            return SmtpDeliveryResult(SmtpOutcome.ACCEPTED)

        self.agent.sender.deliver_message.side_effect = accept
        self.agent.review.approve("m18@test", body="Step 1\n---\nStep 2")
        self.assertEqual(self.db.get_email("m18@test")["status"], "replied")

    def test_escalation_never_overwrites_a_resolved_mail(self):
        j = self.discover(76)
        self.store.claim_next("worker", 60)
        self.store.fail_job(j["id"], "error", 1, [60], actor="worker")
        self.db.mark_processed("m76@test", "Done", CUSTOMER, status="replied")
        with self.assertRaises(ValueError):
            self.store.escalate_job(j["id"], "operator", "duplicate")
        self.assertEqual(self.db.get_email("m76@test")["status"], "replied")
        self.assertEqual(self.store.get_job(j["id"])["status"], "dead_letter")

    def test_malformed_message_id_never_stops_discovery(self):
        with patch.object(
            MailFetcher,
            "extract_message_id",
            side_effect=[ValueError("invalid header"), "m42@test"],
        ):
            result = self.agent.ingestion.ingest(self.fetcher)
        self.assertEqual(result.scanned_uids, (41, 42))
        self.assertEqual(self.store.count_jobs(), 2)
        first = self.store.get_job(result.discovered_job_ids[0])
        self.assertEqual(first["message_id"], f"generated-{first['raw_sha256'][:32]}@local")

    def test_approval_rejects_wrong_spool_message_even_with_valid_digest(self):
        self.store.bind_mailbox(ACCOUNT, self.spool)
        other = self.spool.store("other", raw(77))
        self.store.record_discovery(
            job_id="j",
            account=ACCOUNT,
            folder="INBOX",
            uid_validity="7",
            imap_uid=66,
            message_id="m66@test",
            raw_path=other.path,
            raw_sha256=other.sha256,
        )
        self.store.claim_next("worker", 60)
        self.store.complete_job("j", "draft_ready", actor="worker")
        self.db.mark_processed("m66@test", "Question", CUSTOMER, status="draft_ready")
        with self.assertRaisesRegex(ValueError, "原始邮件"):
            self.agent.review.approve("m66@test", body="Step 1")
        self.agent.sender.deliver_message.assert_not_called()

    def test_transfer_preserves_confirmation_and_blocks_foreign_resend(self):
        self.store.bind_mailbox(ACCOUNT, self.spool)
        self.discover(17)
        self.store.claim_next("worker", 60)
        self.db.mark_processed("m17@test", "Question", CUSTOMER, status="pending")
        key = self.agent.delivery.prepare_reply(
            job_id="17",
            business_message_id="m17@test",
            recipient=CUSTOMER,
            subject="Question",
            body="Reply",
            in_reply_to="m17@test",
            created_by="auto",
        )
        self.store.mark_delivery_sending(key, 60)
        self.store.mark_delivery_uncertain(key, "network error")
        self.store.escalate_job("17", "admin", "please verify")
        self.assertEqual(self.store.get_job("17")["status"], "awaiting_confirmation")
        self.agent.sender.account = "new@example.org"
        with self.assertRaisesRegex(ValueError, "邮箱"):
            self.agent.delivery.authorize_resend(key, "admin", "wrong mailbox")
        self.assertEqual(self.store.get_delivery(key)["status"], "uncertain")
        self.agent.sender.deliver_message.assert_not_called()
        self.agent.sender.account = ACCOUNT
        self.agent.delivery.confirm_sent(key, "admin", "verified sent")
        self.assertEqual(self.store.get_job("17")["status"], "sent")
