"""只用合成邮件复测回复所用会话、收件日期和跨日统计。"""

import imaplib
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.delivery_service import DeliveryService
from email_agent.application.email_service import EmailAgent
from email_agent.application.mail_ingestion import MailIngestionService
from email_agent.application.mail_worker import MailJobWorker
from email_agent.application.review_service import ReviewService
from email_agent.domain.mail_jobs import JobStatus
from email_agent.domain.models import IntentResult, KnowledgeHit, ParsedEmail
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.mail_fetcher import MailFetcher
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.mail_sender import MailSender, SmtpDeliveryResult, SmtpOutcome
from email_agent.infrastructure.raw_mail_spool import RawMailSpool

CUSTOMER = "alice@example.org"
ACCOUNT = "support@example.org"
RAW = (
    b"From: Alice <alice@example.org>\r\n"
    b"Message-ID: <m@test>\r\n"
    b"Subject: Offline\r\n"
    b"Date: Sun, 23 Aug 2026 23:10:00 -0700\r\n\r\nNo link."
)


class ContextTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = EmailDB(str(self.root / "db"))
        self.addCleanup(self.db.conn.close)
        self.store = MailJobStore(self.db)
        self.fetcher = MailFetcher("fake", 993, ACCOUNT, "unused")

    def agent(self):
        a = EmailAgent.__new__(EmailAgent)
        a.db = self.db
        a.sender = MailSender("fake", 465, ACCOUNT, "unused")

        def accept(message, timeout, before_send):
            before_send()
            return SmtpDeliveryResult(SmtpOutcome.ACCEPTED)

        a.sender.deliver_message = accept
        a.delivery = DeliveryService(self.store, a.sender)
        a.draft_dir = str(self.root / "drafts")
        a.review = ReviewService(self.db, a.delivery, a.draft_dir)
        a.mode = "semi_auto"
        a.config = {
            "mail": {"account": ACCOUNT},
            "workflow": {"mode": a.mode, "auto_reply_types": [], "always_human_types": []},
        }
        a.logger = Mock()
        a.web_search_config = {"allowed_intents": ["网络连接"]}
        a.top_k = 3
        a.kb = a.retriever = SimpleNamespace(
            store=SimpleNamespace(_identifiers=lambda text: []),
            retrieve=lambda *_: [KnowledgeHit("Check link", "manual", "A", 0.9)],
        )
        intent = IntentResult("网络连接", "neutral", "low", "No link", [], False)
        translation = {"subject": "离线", "body": "网络中断", "keywords": []}
        a.ai = SimpleNamespace(
            analyze_intent=Mock(return_value=intent),
            analyze_intent_async=AsyncMock(return_value=intent),
            translate_for_retrieval=Mock(return_value=translation),
            translate_for_retrieval_async=AsyncMock(return_value=translation),
            generate_reply=Mock(return_value="Unapproved draft."),
            generate_reply_async=AsyncMock(return_value="Unapproved draft."),
        )
        return a

    @staticmethod
    def mail(mid, parent="", sender=CUSTOMER):
        return ParsedEmail(
            mid, "Offline", sender, "", f"Question {mid}", "", "2025-02-03 12:00:00", parent
        )

    async def test_new_subject_has_no_draft_rejected_or_current_message_in_prompt(self):
        a = self.agent()
        await a._process_email_async(self.mail("first"))
        a.review.reject("first")
        self.db.save_conversation(CUSTOMER, "first", "agent", "Legacy rejected draft.")
        a._process_email(self.mail("second"))
        self.assertEqual(a.ai.generate_reply.call_args.kwargs["history"], "")
        self.assertEqual(self.db.get_email("second")["received_at"], "2025-02-03 12:00:00")
        self.assertFalse(
            self.db.conn.execute(
                "SELECT 1 FROM conversation_history WHERE role='agent' AND message_id='second'"
            ).fetchone()
        )
        await a._process_email_async(self.mail("third", "first"))
        history = a.ai.generate_reply_async.call_args.kwargs["history"]
        self.assertIn("Question first", history)
        self.assertNotIn("draft", history)
        self.assertNotIn("Question third", history)
        self.assertFalse(
            [r for r in self.db.get_history_for_sender(CUSTOMER) if r["role"] == "agent"]
        )

    async def test_only_accepted_snapshot_for_this_sender_and_thread(self):
        a = self.agent()
        await a._process_email_async(self.mail("initial"))
        a.review.approve("initial", body="Inspected final reply.")
        self.db.save_conversation(CUSTOMER, "initial", "agent", "Earlier unapproved draft")
        sent_id = self.store.get_active_delivery_for_message("initial")["email_message_id"]
        await a._process_email_async(self.mail("follow-up", sent_id.strip("<>")))
        context = a.ai.generate_reply_async.call_args.kwargs["history"]
        self.assertEqual(
            context, "[customer]: [Offline]\nQuestion initial\n[agent]: Inspected final reply."
        )
        a._process_email(self.mail("other", sent_id, "bob@example.org"))
        self.assertEqual(a.ai.generate_reply.call_args.kwargs["history"], "")
        a._process_email(self.mail("unrelated"))
        self.assertEqual(a.ai.generate_reply.call_args.kwargs["history"], "")
        a._process_email(self.mail("next", "follow-up"))
        context = a.ai.generate_reply.call_args.kwargs["history"]
        self.assertIn("Question follow-up", context)
        self.assertEqual(context.count("Inspected final reply."), 1)
        self.assertNotIn("unapproved", context.lower())

    def test_unconfirmed_legacy_history_stays_out_of_prompt(self):
        a = self.agent()
        self.db.mark_processed(
            "previous", "Offline", CUSTOMER, status="replied", original_body="Old question"
        )
        self.db.save_conversation(CUSTOMER, "previous", "agent", "No delivery receipt")
        a._process_email(self.mail("another", "previous"))
        self.assertNotIn("No delivery receipt", a.ai.generate_reply.call_args.kwargs["history"])

    def test_references_use_only_last_ancestor_for_missing_in_reply_to(self):
        raw = RAW.replace(b"Subject:", b"References: <one@test> <two@test>\r\nSubject:")
        self.assertEqual(self.fetcher.parse_raw_email(raw).in_reply_to, "two@test")
        mixed = raw.replace(b"Subject:", b"In-Reply-To: <three@test>\r\nSubject:")
        self.assertEqual(self.fetcher.parse_raw_email(mixed).in_reply_to, "three@test")

    def test_header_offset_is_converted_before_local_lookback(self):
        parsed = self.fetcher.parse_raw_email(RAW)
        utc = datetime(2026, 8, 24, 6, 10, tzinfo=timezone.utc)
        expected = utc.astimezone().replace(tzinfo=None)
        self.assertEqual(parsed.received_at, expected.strftime("%Y-%m-%d %H:%M:%S"))
        worker = MailJobWorker(
            self.store, None, parse_raw_email=None, clock=lambda: expected + timedelta(days=30)
        )
        self.assertFalse(worker._is_stale(parsed))

    async def test_internal_date_survives_queue_and_controls_age_and_stats(self):
        arrival = datetime(2026, 9, 9, 2, 20, tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
        self.fetcher._conn = Mock()
        self.fetcher._conn.select.return_value = ("OK", [b"1"])
        self.fetcher._conn.response.return_value = ("UIDVALIDITY", [b"7"])
        self.fetcher._conn.uid.side_effect = [
            ("OK", [b"31"]),
            (
                "OK",
                [(b'1 (UID 31 INTERNALDATE " 9-Sep-2026 02:20:00 +0000" BODY[] {180}', RAW), b")"],
            ),
        ]
        spool = RawMailSpool(self.root / "spool")

        def clock():
            return arrival + timedelta(days=29)

        result = MailIngestionService(self.store, spool, ACCOUNT, clock=clock).ingest(self.fetcher)
        self.assertIn("INTERNALDATE", self.fetcher._conn.uid.call_args.args[2])
        [key] = result.discovered_job_ids
        expected = arrival.strftime("%Y-%m-%d %H:%M:%S")
        self.assertEqual(self.store.get_job(key)["received_at"], expected)

        async def open_ticket(message, job_id):
            self.db.open_ticket(message)
            return JobStatus.ESCALATED

        worker = MailJobWorker(
            self.store, spool, parse_raw_email=self.fetcher.parse_raw_email, clock=clock
        )
        [res] = await worker.run_available(open_ticket)
        self.assertEqual(res.status, JobStatus.ESCALATED)
        row = self.db.get_email("m@test")
        self.assertEqual(row["received_at"], expected)
        self.assertIsNotNone(row["first_processed_at"])
        self.assertNotEqual(row["first_processed_at"], expected)
        self.db.mark_processed("m@test", "Offline", CUSTOMER)
        self.assertEqual(self.db.get_email("m@test")["received_at"], expected)
        self.assertEqual(
            self.db.get_today_ticket_stats()["total"], int(arrival.date() == datetime.now().date())
        )

    def test_missing_internal_date_keeps_header_and_legacy_byte_result(self):
        self.fetcher._conn = Mock()
        self.fetcher._conn.uid.return_value = ("OK", [(b"1 (BODY[] {180}", RAW), b")"])
        self.assertEqual(self.fetcher.fetch_uid(31), RAW)
        self.assertEqual(self.fetcher.fetch_uid_with_date(31), (RAW, ""))

    def test_rejected_internal_date_attribute_falls_back_only_on_bad_command(self):
        self.fetcher._conn = Mock()
        self.fetcher._conn.uid.side_effect = [
            imaplib.IMAP4.error("UID command error: BAD Invalid FETCH command"),
            ("OK", [(b"1 (BODY[] {180}", RAW), b")"]),
        ]
        self.assertEqual(self.fetcher.fetch_uid_with_date(31), (RAW, ""))
        self.fetcher._conn.uid.assert_called_with("FETCH", "31", "(BODY.PEEK[])")
        self.fetcher._conn.uid.reset_mock()
        self.fetcher._conn.uid.side_effect = imaplib.IMAP4.abort("Disconnected")
        with self.assertRaises(imaplib.IMAP4.abort):
            self.fetcher.fetch_uid_with_date(31)
        self.assertEqual(self.fetcher._conn.uid.call_count, 1)

    def test_negative_zero_date_is_utc_and_not_local_wall_time(self):
        mail = self.fetcher.parse_raw_email(RAW.replace(b"-0700", b"-0000"))
        utc = datetime(2026, 8, 23, 23, 10, tzinfo=timezone.utc)
        self.assertEqual(mail.received_at, utc.astimezone().strftime("%Y-%m-%d %H:%M:%S"))

    def test_previous_schema_preserves_recorded_time_without_backfill(self):
        path = self.root / "legacy.db"
        legacy = sqlite3.connect(path)
        with legacy:
            legacy.execute(
                "CREATE TABLE processed_emails(message_id TEXT PRIMARY KEY, sender TEXT, subject TEXT, received_at TEXT, status TEXT)"
            )
            legacy.execute(
                "INSERT INTO processed_emails VALUES ('m@test', ?, 'Subject', '2020-03-04', 'replied')",
                (CUSTOMER,),
            )
        legacy.close()
        for _ in range(2):
            db = EmailDB(str(path))
            try:
                row = db.get_email("m@test")
                self.assertEqual(row["received_at"], "2020-03-04")
                self.assertIsNone(row["first_processed_at"])
            finally:
                db.conn.close()

    def test_cycle_in_reply_chain_does_not_include_current_mail_or_repeat_ancestors(self):
        for child, parent in [("current", "old"), ("old", "current")]:
            self.db.open_ticket(self.mail(child, parent))
        messages = self.db.get_reply_history(self.mail("current", "old"))
        self.assertEqual(messages, [{"role": "customer", "content": "[Offline]\nQuestion old"}])
