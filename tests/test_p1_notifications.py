"""在临时 SQLite 上验证通知时效、并发领取和迟到的回写，不连接钉钉。"""

import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.monitoring_service import MonitoringService
from email_agent.domain.monitoring import RuleEvaluation
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.dingtalk import DingTalkResult
from email_agent.infrastructure.monitoring_store import MonitoringStore


class NotificationDeliveryTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.db = EmailDB(str(Path(root.name) / "monitor.db"))
        self.addCleanup(self.db.conn.close)
        self.now = datetime(2026, 12, 17, 12)
        self.store = MonitoringStore(self.db, clock=lambda: self.now)
        self.success = DingTalkResult(True, 200, "", "已接收")
        self.notifier = Mock(configured=True)
        self.notifier.send.return_value = self.success
        self.service = self.monitor("a")

    def monitor(self, worker):
        return MonitoringService(
            Mock(evaluate_and_persist=Mock(return_value=[])),
            self.store,
            self.notifier,
            clock=lambda: self.now,
            worker_id=worker,
        )

    def evaluate(self, active=True, key="imap.failures"):
        event = RuleEvaluation(key, active, "warning", key, "模拟状态", {}, {})
        return self.store.apply_evaluation(event, 1, 60)[0]

    def notification(self, key):
        return self.db.conn.execute(
            "SELECT * FROM alert_notifications WHERE id=?", (key,)
        ).fetchone()

    def test_acknowledgement_suppresses_pending_trigger_and_failed_reminder(self):
        one = self.evaluate(key="one")
        two = self.evaluate(key="two")
        self.now += timedelta(minutes=61)
        reminder = self.evaluate(key="two")
        claimed = self.store.claim_notification(reminder, "a")
        self.store.complete_notification(claimed.id, ok=False, retry_delays_seconds=[60])
        for key in (one, two):
            self.store.acknowledge_alert(self.notification(key)["alert_id"], "admin", "已核实问题")
        self.now += timedelta(minutes=2)
        self.assertEqual(self.service.run_once()["sent"], 0)
        self.notifier.send.assert_not_called()
        for key in (one, two, reminder):
            row = self.notification(key)
            self.assertEqual(row["status"], "suppressed")
            self.assertIsNone(row["next_attempt_at"])
            self.assertIsNone(row["sent_at"])

    def test_only_recovery_is_sent_when_outage_has_already_ended(self):
        trigger = self.evaluate()
        self.now += timedelta(minutes=61)
        reminder = self.evaluate()
        recovery = self.evaluate(False)
        self.assertEqual(self.service.run_once()["sent"], 1)
        self.assertEqual(self.notification(trigger)["status"], "suppressed")
        self.assertEqual(self.notification(reminder)["status"], "suppressed")
        self.assertEqual(self.notification(recovery)["status"], "sent")
        self.assertIn("恢复", self.notifier.send.call_args.args[0]["text"])

    def test_closed_and_reopened_alert_does_not_broadcast_stale_recovery(self):
        self.evaluate()
        recovery = self.evaluate(False)
        fresh = self.evaluate()
        self.assertEqual(self.service.run_once()["sent"], 1)
        self.assertEqual(self.notification(recovery)["status"], "suppressed")
        self.assertEqual(self.notification(fresh)["status"], "sent")

    def test_reactivation_skips_aged_recovery_but_preserves_history(self):
        self.evaluate()
        old = self.evaluate(False)
        self.now += timedelta(days=10)
        self.assertEqual(self.service.run_once()["sent"], 0)
        self.assertEqual(self.notification(old)["status"], "suppressed")
        self.now += timedelta(days=100)
        self.store.cleanup(90, 90)
        self.assertEqual(self.notification(old)["status"], "suppressed")
        self.notifier.send.assert_not_called()

    def test_delayed_open_alert_sends_only_current_snapshot(self):
        old = self.evaluate()
        self.now += timedelta(minutes=61)
        first = self.evaluate()
        self.now += timedelta(minutes=61)
        latest = self.evaluate()
        self.assertEqual(self.service.run_once()["sent"], 1)
        self.assertEqual(self.notification(old)["status"], "suppressed")
        self.assertEqual(self.notification(first)["status"], "suppressed")
        self.assertEqual(self.notification(latest)["status"], "sent")

    def test_acknowledged_between_claim_and_send_is_not_dispatched(self):
        key = self.evaluate()
        item = self.store.claim_notification(key, "a")
        self.store.acknowledge_alert(item.alert_id, "admin", "已确认异常")
        self.service._deliver(item)
        self.notifier.send.assert_not_called()
        self.assertEqual(self.notification(key)["status"], "suppressed")

    def test_slow_batch_and_overlapping_poll_dont_send_the_last_item_twice(self):
        keys = [self.evaluate(key=f"service-{i}") for i in range(3)]
        other = self.monitor("b")
        seen = []

        def slow_send(message):
            seen.append(message["title"])
            self.now += timedelta(seconds=22)
            if len(seen) == 3:
                other.run_once()
            return self.success

        self.notifier.send.side_effect = slow_send
        self.service.run_once()
        self.assertCountEqual(seen, ["service-0", "service-1", "service-2"])
        self.assertTrue(all(self.notification(k)["attempt_count"] == 1 for k in keys))

    def test_reclaimed_by_same_owner_does_not_allow_old_token_or_id_only_write(self):
        key = self.evaluate()
        first = self.store.claim_notification(key, "a", 30)
        self.now += timedelta(seconds=31)
        current = self.store.claim_notification(key, "a", 30)
        self.assertNotEqual(first.lease_token, current.lease_token)
        for owner, token in (("a", first.lease_token), ("b", current.lease_token)):
            self.assertFalse(
                self.store.complete_notification(
                    key, ok=False, lease_owner=owner, lease_token=token
                )
            )
        self.assertFalse(self.store.complete_notification(key, ok=False))
        self.assertEqual(self.notification(key)["status"], "sending")
        self.service._deliver(first)
        self.notifier.send.assert_not_called()
        self.service._deliver(current)
        self.assertEqual(self.notification(key)["status"], "sent")
        self.assertFalse(
            self.store.complete_notification(
                key, ok=False, lease_owner="a", lease_token=first.lease_token
            )
        )
        self.assertEqual(self.notification(key)["status"], "sent")

    def test_late_failure_cannot_reopen_another_workers_completed_notification(self):
        key = self.evaluate()
        old = self.store.claim_notification(key, "a", 10)
        self.now += timedelta(seconds=11)
        self.assertEqual(self.monitor("b").run_once()["sent"], 1)
        self.store.complete_notification(old.id, ok=False, retry_delays_seconds=[60])
        self.assertEqual(self.notification(key)["status"], "sent")
        self.assertIsNone(self.notification(key)["next_attempt_at"])

    def test_failed_delivery_does_not_abort_other_alerts_or_retry_in_same_batch(self):
        self.evaluate(key="first")
        self.now += timedelta(seconds=1)
        self.evaluate(key="second")

        def send(message):
            if message["title"] == "first":
                raise RuntimeError("sensitive contents must not be copied")
            return self.success

        self.notifier.send.side_effect = send
        result = self.service.run_once()
        self.assertEqual((result["claimed"], result["sent"], result["failed"]), (2, 1, 1))
        failure = self.db.conn.execute(
            "SELECT * FROM alert_notifications WHERE status='failed'"
        ).fetchone()
        self.assertNotIn("sensitive", failure["error_summary"])
        self.assertEqual(failure["attempt_count"], 1)

    def test_already_submitted_webhook_is_not_reclaimed_after_expiry(self):
        key = self.evaluate()
        other = self.monitor("b")

        def slow_send(_message):
            if self.notifier.send.call_count == 1:
                self.now += timedelta(seconds=61)
                other.run_once()
            return self.success

        self.notifier.send.side_effect = slow_send
        self.service.run_once()
        self.assertEqual(self.notifier.send.call_count, 1)
        row = self.notification(key)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error_code"], "delivery_unknown")
        self.assertIsNone(row["next_attempt_at"])
        self.assertEqual(self.service.run_once()["claimed"], 0)

    def test_invalid_stored_payload_does_not_block_next_notification(self):
        for i, invalid in enumerate(("{", '["invalid"]')):
            key = self.evaluate(key=f"bad-{i}")
            with self.db.conn:
                self.db.conn.execute(
                    "UPDATE alert_notifications SET payload_json=? WHERE id=?", (invalid, key)
                )
        valid = self.evaluate(key="valid")
        self.assertEqual(self.service.run_once()["sent"], 1)
        self.assertEqual(self.notifier.send.call_count, 1)
        self.assertEqual(self.notification(valid)["status"], "sent")
        self.assertEqual(self.notification(key)["status"], "suppressed")

    def test_pending_legacy_row_is_rechecked_even_without_an_active_notifier(self):
        key = self.evaluate()
        with self.db.conn:
            self.db.conn.execute("UPDATE monitor_alerts SET status='acknowledged'")
        reopened = MonitoringStore(self.db, clock=lambda: self.now)
        self.assertIsNone(reopened.claim_notification(key, "monitor"))
        self.assertEqual(self.notification(key)["status"], "suppressed")

    def test_cross_process_legacy_completion_does_not_steal_owner_lease(self):
        key = self.evaluate()
        self.store.claim_notification(key, "a")
        other = MonitoringStore(self.db, clock=lambda: self.now)
        self.assertFalse(other.complete_notification(key, ok=True))
        self.assertTrue(self.store.complete_notification(key, ok=True))
