import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.domain.monitoring import RuleEvaluation
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.monitoring_store import MonitoringStore
from email_agent.infrastructure.ticket_store import TicketStore


class DingTalkMailEventsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = EmailDB(str(Path(temp.name) / "mail.db"))
        self.addCleanup(self.db.conn.close)
        self.now = datetime(2026, 12, 18, 10)
        self.store = MonitoringStore(self.db, clock=lambda: self.now)
        self.jobs = MailJobStore(self.db, clock=lambda: self.now)

    def discover(self, uid, message, status="pending", sender="sender@example.org"):
        self.jobs.record_discovery(
            job_id=f"job-{uid}",
            account="service@example.org",
            folder="INBOX",
            uid_validity="1",
            imap_uid=uid,
            message_id=message,
            raw_path="unused.eml",
            raw_sha256="unused",
        )
        if sender is not None:
            self.db.mark_processed(message, "private subject", sender, status=status)
        self.job_status(uid, status)

    def job_status(self, uid, status):
        with self.db.conn as conn:
            conn.execute("UPDATE mail_jobs SET status=? WHERE id=?", (status, f"job-{uid}"))

    def assert_counts(self, notification_id, new, drafts, escalated):
        row = self.db.conn.execute(
            "SELECT * FROM alert_notifications WHERE id=?", (notification_id,)
        ).fetchone()
        self.assertEqual(row["kind"], "mail_activity")
        self.assertIsNone(row["alert_id"])
        self.assertEqual(row["status"], "pending")
        self.assertEqual(
            json.loads(row["payload_json"]),
            {"new_count": new, "draft_count": drafts, "escalated_count": escalated},
        )

    def test_opt_in_persists_snapshot_and_only_counts_new_jobs_even_at_same_time(self):
        self.discover(1, "history")
        self.assertFalse(self.store.mail_notifications_enabled())
        self.assertIsNone(self.store.collect_mail_notifications())
        self.assertTrue(self.store.enable_mail_notifications())
        self.db.update_status("history", "draft_ready")
        self.job_status(1, "draft_ready")
        self.discover(2, "history", "draft_ready")
        self.discover(3, "a", "draft_ready")
        self.discover(4, "a", "draft_ready")
        self.discover(5, "b", "escalated")
        self.store = MonitoringStore(self.db)
        self.assertTrue(self.store.mail_notifications_enabled())
        self.assertTrue(self.store.enable_mail_notifications())
        self.assert_counts(self.store.collect_mail_notifications(), 2, 1, 1)
        self.assertIsNone(self.store.collect_mail_notifications())

    def test_monitor_only_database_has_no_backlog_or_mail_table_dependency(self):
        db = EmailDB(str(Path(self.db.db_path).with_name("monitor.db")))
        self.addCleanup(db.conn.close)
        monitor = MonitoringStore(db)
        self.assertFalse(monitor.enable_mail_notifications())
        self.assertFalse(monitor.mail_notifications_enabled())
        self.assertIsNone(monitor.collect_mail_notifications())
        monitor.disable_mail_notifications()

    def test_promotions_and_facebook_do_not_emit_new_or_overdue_reminders(self):
        self.store.enable_mail_notifications()
        self.discover(1, "social", "draft_ready", sender="notify@facebookmail.com")
        self.discover(2, "promo", "escalated")
        self.discover(3, "bulk", "skipped_promotion")
        self.discover(4, "customer", "escalated")
        with self.db.conn as conn:
            conn.execute(
                "UPDATE processed_emails SET subject='展会邀请函，欢迎参观' WHERE message_id='promo'"
            )
            conn.execute("UPDATE processed_emails SET first_processed_at='2026-12-18 09:00:00'")
        self.assert_counts(self.store.collect_mail_notifications(), 1, 0, 1)
        self.now += timedelta(hours=25)
        # 无论工作台是否已创建人工工单表，均不得将历史广告计为逾期。
        for initialized in (False, True):
            if initialized:
                TicketStore(self.db)
            with self.subTest(initialized=initialized):
                overdue = TicketStore.overdue_since(self.db.conn, 0, self.now)
                self.assertEqual([mail_id for mail_id, _ in overdue], ["customer"])

    def test_existing_subscription_upgrade_does_not_remind_for_reimported_legacy_mail(self):
        self.db.mark_processed("legacy", "old", "customer@example.org", status="escalated")
        self.store.enable_mail_notifications()
        with self.db.conn as conn:
            conn.execute("DELETE FROM ticket_reminder_receipts")
            conn.execute("UPDATE processed_emails SET first_processed_at='2026-10-01 10:30:00'")
            conn.execute("DROP TABLE mail_notification_subscription")
            conn.execute(
                "CREATE TABLE mail_notification_subscription(id INTEGER PRIMARY KEY,enabled INTEGER,job_floor INTEGER,alert_floor INTEGER)"
            )
            conn.execute("INSERT INTO mail_notification_subscription VALUES (1,1,0,0)")
        self.discover(1, "legacy", "escalated", sender=None)
        upgraded = MonitoringStore(self.db, clock=lambda: self.now)
        self.assertTrue(upgraded.mail_notifications_enabled())
        self.assertIsNone(upgraded.collect_mail_notifications())

    def test_overdue_is_counted_once_per_follow_up_and_never_for_old_mail(self):
        tickets = TicketStore(self.db, clock=lambda: self.now)
        self.discover(1, "old", "escalated")
        self.store.enable_mail_notifications()
        self.discover(2, "new", "escalated")
        with self.db.conn as conn:
            conn.execute("UPDATE processed_emails SET first_processed_at=?", (str(self.now),))
        self.assert_counts(self.store.collect_mail_notifications(), 1, 0, 1)
        self.now += timedelta(hours=24, minutes=1)
        self.assertEqual(tickets.list_tickets(status="overdue")["total"], 2)

        def check_overdue():
            identifier = self.store.collect_mail_notifications()
            payload = self.db.conn.execute(
                "SELECT payload_json FROM alert_notifications WHERE id=?", (identifier,)
            ).fetchone()[0]
            self.assertEqual(
                json.loads(payload),
                {
                    "new_count": 0,
                    "draft_count": 0,
                    "escalated_count": 0,
                    "overdue_count": 1,
                },
            )
            self.assertIsNone(self.store.collect_mail_notifications())

        check_overdue()
        tickets.update_ticket("new", action="claim", actor="admin", version=0)
        self.assertIsNone(self.store.collect_mail_notifications())
        self.now += timedelta(hours=25)
        check_overdue()
        tickets.update_ticket("new", action="wait", actor="admin", version=1)
        self.now += timedelta(hours=25)
        self.assertIsNone(self.store.collect_mail_notifications())
        tickets.update_ticket("new", action="resume", actor="admin", version=2)
        self.now += timedelta(hours=25)
        self.store.disable_mail_notifications()
        self.store.enable_mail_notifications()
        self.assertIsNone(self.store.collect_mail_notifications())

    def test_empty_job_based_receipts_remain_untouched_after_activation(self):
        self.db = EmailDB(str(Path(self.db.db_path).with_name("previous.db")))
        self.addCleanup(self.db.conn.close)
        self.jobs = MailJobStore(self.db)
        self.db.conn.executescript("""
            CREATE TABLE mail_notification_receipts (
                job_id TEXT PRIMARY KEY,
                draft_counted INTEGER NOT NULL,
                escalation_counted INTEGER NOT NULL
            );
            CREATE TABLE mail_notification_subscription (
                id INTEGER PRIMARY KEY CHECK(id=1),
                enabled INTEGER NOT NULL,
                job_floor INTEGER NOT NULL,
                alert_floor INTEGER NOT NULL
            );
        """)
        self.store = MonitoringStore(self.db)
        self.discover(1, "history")
        self.assertTrue(self.store.enable_mail_notifications())
        self.discover(2, "fresh", "draft_ready")
        self.assert_counts(self.store.collect_mail_notifications(), 1, 1, 0)
        self.assertIsNone(self.store.collect_mail_notifications())
        self.assertEqual(
            self.db.conn.execute("SELECT message_id FROM mail_message_receipts").fetchone()[0],
            "fresh",
        )
        self.store.disable_mail_notifications()
        self.assertEqual(
            self.db.conn.execute("SELECT job_id FROM mail_notification_receipts").fetchall(),
            [],
        )

    def test_refetch_of_legacy_ticket_without_an_original_job_is_not_new(self):
        self.db.mark_processed("legacy", "private", "customer@example.org", status="draft_ready")
        self.store.enable_mail_notifications()
        self.discover(1, "legacy", "draft_ready")
        self.assertIsNone(self.store.collect_mail_notifications())
        self.discover(2, "new", "escalated")
        self.assert_counts(self.store.collect_mail_notifications(), 1, 0, 1)

    def test_waits_for_sender_then_counts_status_changes_once(self):
        self.store.enable_mail_notifications()
        self.discover(1, "not-parsed", sender=None)
        self.assertIsNone(self.store.collect_mail_notifications())
        self.db.mark_processed("not-parsed", "private", "customer@example.org")
        self.assert_counts(self.store.collect_mail_notifications(), 1, 0, 0)
        self.db.update_status("not-parsed", "draft_ready")
        self.job_status(1, "draft_ready")
        self.assert_counts(self.store.collect_mail_notifications(), 0, 1, 0)
        self.db.update_status("not-parsed", "escalated")
        self.job_status(1, "escalated")
        self.assert_counts(self.store.collect_mail_notifications(), 0, 0, 1)
        self.assertIsNone(self.store.collect_mail_notifications())

    def test_skips_self_stale_and_duplicate_jobs(self):
        self.store.enable_mail_notifications()
        self.discover(1, "self", "escalated", sender="SERVICE@EXAMPLE.ORG")
        self.discover(2, "alias", "skipped_self")
        self.job_status(2, "escalated")
        self.discover(3, "duplicate", "draft_ready")
        self.job_status(3, "duplicate")
        self.discover(4, "expired", "escalated")
        self.job_status(4, "skipped_stale")
        self.discover(5, "facebook", "escalated", sender="news@facebookmail.com")
        self.discover(6, "ad", "pending")
        self.job_status(6, "skipped_promotion")
        self.assertIsNone(self.store.collect_mail_notifications())

    def test_replied_rejected_or_delivering_mail_never_needs_review(self):
        self.store.enable_mail_notifications()
        for i, status in enumerate(("prepared", "sending", "uncertain", "accepted"), start=1):
            self.discover(i, status, "draft_ready")
            with self.db.conn as conn:
                conn.execute(
                    """INSERT INTO outbound_deliveries
                       (id,business_message_id,email_message_id,recipient,subject,body,
                        body_sha256,status,created_by,created_at)
                       VALUES (?,?,?,'private','','','',?,'admin',CURRENT_TIMESTAMP)""",
                    (status, status, status, status),
                )
        self.discover(5, "done", "draft_ready")
        self.db.update_status("done", "replied")
        self.discover(6, "rejected", "draft_ready")
        self.db.update_status("rejected", "rejected")
        self.assert_counts(self.store.collect_mail_notifications(), 6, 0, 0)

    def test_disable_revokes_claims_and_skips_backlog_after_reenable(self):
        self.store.enable_mail_notifications()
        self.discover(1, "early")
        event = self.store.collect_mail_notifications()
        claim = self.store.claim_notification(event, "worker")
        self.store.disable_mail_notifications()
        self.assertFalse(self.store.mail_notifications_enabled())
        self.assertFalse(self.store.begin_dispatch(claim))
        self.discover(2, "paused", "draft_ready")
        self.assertIsNone(self.store.collect_mail_notifications())
        self.store.enable_mail_notifications()
        self.assertIsNone(self.store.collect_mail_notifications())
        self.assertEqual(self.store.claim_notifications("worker"), [])
        self.discover(3, "fresh")
        self.assert_counts(self.store.collect_mail_notifications(), 1, 0, 0)

    def test_atomic_outbox_and_concurrent_collectors(self):
        self.store.enable_mail_notifications()
        self.discover(1, "fresh", "draft_ready")
        with (
            patch.object(self.store, "_queue_notification", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            self.store.collect_mail_notifications()
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.store.collect_mail_notifications(), range(4)))
        (notification_id,) = [item for item in results if item]
        self.assert_counts(notification_id, 1, 1, 0)

    def test_old_inflight_failure_is_recorded_without_retry_after_reactivation(self):
        self.store.enable_mail_notifications()
        self.discover(1, "inflight")
        event = self.store.collect_mail_notifications()
        item = self.store.claim_notification(event, "worker")
        self.assertTrue(self.store.begin_dispatch(item))
        self.store.disable_mail_notifications()
        self.store.enable_mail_notifications()
        self.assertTrue(
            self.store.complete_notification(
                item.id, ok=False, error_code="timeout", retry_delays_seconds=[1]
            )
        )
        self.now += timedelta(minutes=1)
        self.assertEqual(self.store.claim_notifications("worker"), [])

    def test_worker_never_claims_a_test_awaiting_explicit_delivery(self):
        test_id = self.store.queue_test_notification({"title": "test"})
        self.assertEqual(self.store.claim_notifications("worker", include_tests=False), [])
        self.assertEqual(self.store.claim_notification(test_id, "test-worker").id, test_id)

    def test_activation_preserves_old_alerts_without_forwarding_them(self):
        def evaluate(active):
            rule = RuleEvaluation("imap", active, "critical", "offline", "mail", {}, {})
            self.store.apply_evaluation(rule, recovery_checks=1, reminder_cooldown_minutes=1)

        evaluate(True)
        (leased,) = self.store.claim_notifications("worker")
        self.store.enable_mail_notifications()
        self.assertFalse(self.store.begin_dispatch(leased))
        self.assertEqual(self.store.alert_counts()["open"], 1)
        self.assertEqual(self.store.claim_notifications("worker"), [])
        self.now += timedelta(minutes=2)
        evaluate(True)
        self.assertEqual(self.store.claim_notifications("worker"), [])
        evaluate(False)
        self.assertEqual(self.store.claim_notifications("worker"), [])
        evaluate(True)
        test_id = self.store.queue_test_notification({"title": "test"})
        self.assertEqual(self.store.claim_notification(test_id, "worker").kind, "test")
        (fresh,) = self.store.claim_notifications("worker")
        self.assertEqual(fresh.kind, "triggered")
