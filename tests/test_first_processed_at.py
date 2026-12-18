"""用旧版工单、会话和任务事件验证首次处理时间的证据与修复范围。"""

import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.processing_time import repair_first_processed_at


class FirstProcessedAtTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = EmailDB(str(Path(tmp.name) / "mail.db"))
        self.addCleanup(self.db.conn.close)
        self.now = datetime(2026, 10, 23, 9, 8)
        self.jobs = MailJobStore(self.db, clock=lambda: self.now)

    def discover(self, uid, message_id, received_at=""):
        self.jobs.record_discovery(
            job_id=f"job-{uid}",
            account="support@example.org",
            folder="INBOX",
            uid_validity="1",
            imap_uid=uid,
            message_id=message_id,
            raw_path="unused",
            raw_sha256="unused",
            received_at=received_at,
        )

    def legacy(self, uid=1, *, status="draft_ready", received_at="", retry=False):
        mid = f"m{uid}"
        self.discover(uid, mid, received_at)
        job = self.jobs.claim_next("worker", lease_seconds=60)
        if retry:
            self.now += timedelta(seconds=5)
            self.jobs.fail_job(job["id"], "offline", 3, [60], "worker")
            self.now += timedelta(seconds=65)
            job = self.jobs.claim_next("worker", lease_seconds=60)
        self.now += timedelta(seconds=3)
        stamp = self.now.strftime("%Y-%m-%d %H:%M:%S")
        # 旧版先把首次入库时间写到 received_at，再追加客户会话。
        with self.db.conn as conn:
            conn.execute(
                """INSERT INTO processed_emails(message_id,subject,sender,received_at,status)
                   VALUES (?, 'Question', 'customer@example.org', ?, ?)""",
                (mid, stamp, status),
            )
            conn.execute(
                """INSERT INTO conversation_history(message_id,sender_email,role,created_at)
                   VALUES (?, 'customer@example.org', 'customer', ?)""",
                (mid, stamp),
            )
        self.now += timedelta(seconds=5)
        self.jobs.complete_job(job["id"], status, "worker")

    def test_preview_does_not_mutate_and_apply_only_repairs_verified_drafts_once(self):
        self.legacy()
        self.legacy(2, status="escalated")
        expected = {"missing": 1, "eligible": 1, "updated": 0, "unresolved": 0}
        self.assertEqual(self.db.repair_first_processed_at(), expected)
        before = dict(self.db.get_email("m1"))
        self.assertIsNone(before["first_processed_at"])
        self.assertEqual(self.db.repair_first_processed_at(apply=True), {**expected, "updated": 1})
        self.assertEqual(
            dict(self.db.get_email("m1")),
            {**before, "first_processed_at": "2026-10-23 09:08:03"},
        )
        self.assertIsNone(self.db.get_email("m2")["first_processed_at"])
        self.assertEqual(self.db.repair_first_processed_at(apply=True)["updated"], 0)
        self.assertEqual(self.db.repair_first_processed_at(status=None)["eligible"], 1)

    def test_retry_accepts_a_verified_insert_inside_the_second_processing_window(self):
        self.legacy(retry=True)
        self.assertEqual(self.db.repair_first_processed_at(apply=True)["updated"], 1)
        self.assertEqual(self.db.get_email("m1")["first_processed_at"], "2026-10-23 09:09:13")
        self.db.mark_processed("m1", "Retry", "customer@example.org")
        self.assertEqual(self.db.get_email("m1")["first_processed_at"], "2026-10-23 09:09:13")

    def test_skip_unverified_conflicting_or_ambiguous_evidence(self):
        for uid in range(1, 9):
            self.legacy(uid)
        self.legacy(9, received_at="2026-10-22 00:00:00")
        self.discover(10, "m8")
        with self.db.conn as conn:
            conn.execute("DELETE FROM conversation_history WHERE message_id='m1'")
            conn.execute("UPDATE conversation_history SET role='agent' WHERE message_id='m2'")
            conn.execute(
                "UPDATE conversation_history SET sender_email='other' WHERE message_id='m3'"
            )
            conn.execute(
                "UPDATE conversation_history SET created_at='2026-10-23 09:08:28' WHERE message_id='m4'"
            )
            conn.execute(
                "DELETE FROM mail_job_events WHERE job_id='job-5' AND event_type='claimed'"
            )
            conn.execute(
                "DELETE FROM mail_job_events WHERE job_id='job-6' AND event_type='completed'"
            )
            conn.execute(
                "UPDATE processed_emails SET first_processed_at='2026-10-22 01:02:03' WHERE message_id='m7'"
            )
        self.assertEqual(
            self.db.repair_first_processed_at(apply=True, status=None),
            {"missing": 8, "eligible": 0, "updated": 0, "unresolved": 8},
        )
        self.assertEqual(self.db.get_email("m7")["first_processed_at"], "2026-10-22 01:02:03")

    def test_match_during_retry_wait_is_not_processing_evidence(self):
        self.legacy(retry=True)
        with self.db.conn as conn:
            conn.execute("UPDATE processed_emails SET received_at='2026-10-23 09:08:30'")
            conn.execute("UPDATE conversation_history SET created_at='2026-10-23 09:08:30'")
        self.assertEqual(self.db.repair_first_processed_at(apply=True)["updated"], 0)
        self.assertIsNone(self.db.get_email("m1")["first_processed_at"])

    def test_without_a_job_ledger_the_received_time_remains_a_separate_fact(self):
        other = EmailDB(str(Path(self.db.db_path).with_name("legacy.db")))
        self.addCleanup(other.conn.close)
        with other.conn as conn:
            conn.execute("""INSERT INTO processed_emails(message_id,received_at,status)
                            VALUES ('old','2020-03-04','draft_ready')""")
        self.assertEqual(other.repair_first_processed_at(apply=True)["unresolved"], 1)
        row = other.get_email("old")
        self.assertIsNone(row["first_processed_at"])
        self.assertEqual(row["received_at"], "2020-03-04")

    def test_preview_requires_no_writable_handle_or_schema_migration(self):
        self.legacy()
        uri = Path(self.db.db_path).as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        self.addCleanup(conn.close)
        self.assertEqual(repair_first_processed_at(conn)["eligible"], 1)
        self.assertFalse(conn.in_transaction)
        self.assertEqual(conn.total_changes, 0)
        self.assertIsNone(self.db.get_email("m1")["first_processed_at"])

    def test_invalid_flag_or_ongoing_transaction_cannot_apply_or_commit_pending_edits(self):
        self.legacy()
        with self.assertRaises(ValueError):
            repair_first_processed_at(self.db.conn, apply="false")
        self.db.conn.execute("UPDATE processed_emails SET status='rejected'")
        with self.assertRaises(ValueError):
            repair_first_processed_at(self.db.conn, apply=True)
        self.assertTrue(self.db.conn.in_transaction)
        self.db.conn.rollback()
        self.assertEqual(self.db.get_email("m1")["status"], "draft_ready")
        self.assertIsNone(self.db.get_email("m1")["first_processed_at"])

    def test_failed_batch_does_not_leave_partial_updates(self):
        self.legacy()
        self.legacy(2)
        with self.db.conn as conn:
            conn.execute("""
                CREATE TRIGGER abort_repair BEFORE UPDATE OF first_processed_at ON processed_emails
                WHEN NEW.message_id='m2' BEGIN SELECT RAISE(ABORT,'interrupted'); END
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            repair_first_processed_at(self.db.conn, apply=True)
        self.assertFalse(self.db.conn.in_transaction)
        self.assertIsNone(self.db.get_email("m1")["first_processed_at"])
        self.assertIsNone(self.db.get_email("m2")["first_processed_at"])
