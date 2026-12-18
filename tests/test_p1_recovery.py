"""异常恢复只能处置本地记录，不能伪造投递结果或更改历史邮件的已读标记。"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.email_service import EmailAgent
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.raw_mail_spool import RawMailSpool


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.db = EmailDB(self.base / "emails.db")
        self.addCleanup(self.db.conn.close)
        self.spool = RawMailSpool(self.base / "inbox_spool")
        self.store = MailJobStore(self.db)

    def discover(self, uid=4, **kw):
        original = self.spool.store(str(uid), b"Message-ID: <a@test>\r\n\r\nHelp")
        return self.store.record_discovery(
            job_id=str(uid),
            account="a",
            folder="INBOX",
            uid_validity="9",
            imap_uid=uid,
            message_id="a@test",
            raw_path=original.path,
            raw_sha256=original.sha256,
            **kw,
        )[0]

    def test_duplicate_resolves_without_synthetic_smtp_or_changes_to_original(self):
        self.db.mark_processed("a@test", "Original", "user@test", status="replied")
        self.discover()
        self.store.claim_next("worker", 60)
        job = self.store.complete_job("4", "sent", actor="worker")
        self.assertEqual(job["status"], "duplicate")
        self.assertEqual(self.db.get_email("a@test")["status"], "replied")
        self.assertIsNone(self.store.get_active_delivery_for_message("a@test"))
        self.assertEqual(self.store.get_events("4")[-1]["event_type"], "duplicate_skipped")
        self.assertEqual(self.store.get_operation_counts()["dead_letter"], 0)

    def test_no_original_evidence_cannot_be_treated_as_sent(self):
        self.discover()
        self.store.claim_next("worker", 60)
        with self.assertRaises(ValueError):
            self.store.complete_job("4", "sent", actor="worker")

    def test_held_seen_rows_are_not_marked_or_counted_as_synced(self):
        stamp = "2026-12-03 12:32:52"
        job = self.discover(received_at=stamp)
        self.assertEqual(job["received_at"], stamp)
        self.store.claim_next("worker", 60)
        self.store.complete_job("4", "escalated", actor="worker")
        with self.store._connect() as c:
            c.execute("UPDATE mail_jobs SET seen_hold=1")
        self.assertEqual(self.store.jobs_ready_to_mark_seen(), [])
        self.assertIsNone(self.store.get_job("4")["seen_at"])

    def test_spool_relocates_validated_paths_in_new_runtime_only(self):
        self.store.bind_mailbox("a", self.spool)
        job = self.discover()
        self.assertFalse(Path(job["raw_path"]).is_absolute())
        data = self.spool.read(job["raw_path"])
        self.assertIn(b"Help", data)
        old = self.base / "old" / "inbox_spool" / job["raw_path"]
        with self.store._connect() as conn:
            conn.execute("UPDATE mail_jobs SET raw_path=?", (str(old),))
        other = MailJobStore(self.db)
        other.bind_mailbox("a", self.spool)
        self.assertEqual(other.get_job("4")["raw_path"], job["raw_path"])
        self.assertEqual(self.spool.read(other.get_job("4")["raw_path"]), data)

    def test_cleanup_failure_cannot_delete_or_block_new_work(self):
        unsafe = self.base / "outside.eml"
        unsafe.write_bytes(b"Do not delete")
        self.discover()
        with self.store._connect() as c:
            c.execute(
                "UPDATE mail_jobs SET raw_path=?,status='sent',updated_at='2000-01-01'",
                (str(unsafe),),
            )
        agent = EmailAgent.__new__(EmailAgent)
        agent.raw_spool = self.spool
        agent.mail_jobs = self.store
        agent.spool_retention_days = 30
        agent.logger = Mock()
        agent._cleanup_expired_spool()
        self.assertEqual(unsafe.read_bytes(), b"Do not delete")
        self.assertTrue(agent.logger.warning.called)
        self.assertTrue(self.store.get_job("4")["raw_path"])
