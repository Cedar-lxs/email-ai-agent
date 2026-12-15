import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.domain.monitoring import RuleEvaluation
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.monitoring_store import MonitoringStore


class MutableClock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


class MonitoringStoreTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = EmailDB(str(Path(self.temp.name) / "monitoring.db"))
        self.clock = MutableClock(datetime(2026, 9, 29, 8, 0, 0))
        self.store = MonitoringStore(self.db, clock=self.clock)

    def tearDown(self):
        self.db.conn.close()
        self.temp.cleanup()

    def evaluation(self, active=True):
        return RuleEvaluation(
            rule_key="imap.consecutive_failures",
            active=active,
            severity="critical",
            title="IMAP 连续收信失败",
            summary="连续失败 3 次",
            current_value={"failures": 3 if active else 0},
            threshold={"failures": 3},
        )


class MonitoringStoreSchemaTests(MonitoringStoreTestCase):
    def test_initialization_migrates_in_place_and_preserves_mail(self):
        self.db.mark_processed("m1", "subject", "customer@example.com")
        MonitoringStore(self.db, clock=self.clock)

        tables = {
            row[0]
            for row in self.db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        self.assertTrue(
            {
                "health_events",
                "monitor_heartbeats",
                "monitor_alerts",
                "alert_notifications",
            }.issubset(tables)
        )
        self.assertEqual(self.db.get_email("m1")["subject"], "subject")

    def test_record_event_persists_only_allowed_bounded_metadata(self):
        event_id = self.store.record_event(
            "llm",
            "intent",
            "failure",
            provider="deepseek",
            error_code="timeout",
            http_status=504,
            metadata={"attempts": 3, "duration_ms": 1200, "ignored": "value"},
        )

        row = self.db.conn.execute("SELECT * FROM health_events WHERE id=?", (event_id,)).fetchone()
        self.assertEqual(row["provider"], "deepseek")
        self.assertEqual(row["http_status"], 504)
        self.assertEqual(
            json.loads(row["metadata_json"]),
            {
                "attempts": 3,
                "duration_ms": 1200,
            },
        )

    def test_record_event_rejects_sensitive_metadata_keys(self):
        for key in ("body", "prompt", "secret", "webhook", "attachment"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.store.record_event("llm", "reply", "failure", metadata={key: "private"})


class MonitoringStoreLifecycleTests(MonitoringStoreTestCase):
    def test_heartbeat_preserves_latest_start_and_failure(self):
        self.store.start_heartbeat("mail_poll")
        self.clock.value += timedelta(seconds=5)
        self.store.finish_heartbeat("mail_poll", success=False, error_code="timeout")

        heartbeat = self.store.get_heartbeat("mail_poll")
        self.assertEqual(heartbeat["last_status"], "failure")
        self.assertEqual(heartbeat["last_error_code"], "timeout")
        self.assertTrue(heartbeat["started_at"])
        self.assertTrue(heartbeat["failed_at"])

    def test_heartbeat_preserves_first_start_across_repeated_runs(self):
        self.store.start_heartbeat("monitor")
        first = self.store.get_heartbeat("monitor")["first_started_at"]
        self.clock.value += timedelta(minutes=5)
        self.store.finish_heartbeat("monitor", success=True)
        self.clock.value += timedelta(minutes=5)
        self.store.start_heartbeat("monitor")

        heartbeat = self.store.get_heartbeat("monitor")
        self.assertEqual(heartbeat["first_started_at"], first)
        self.assertNotEqual(heartbeat["started_at"], first)

    def test_alert_deduplicates_reminds_acknowledges_and_recovers(self):
        created = self.store.apply_evaluation(
            self.evaluation(), recovery_checks=2, reminder_cooldown_minutes=60
        )
        self.assertEqual(len(created), 1)
        alert = self.store.list_alerts(["open"], 1, 20)["alerts"][0]

        duplicate = self.store.apply_evaluation(
            self.evaluation(), recovery_checks=2, reminder_cooldown_minutes=60
        )
        self.assertEqual(duplicate, [])

        self.clock.value += timedelta(minutes=61)
        reminder = self.store.apply_evaluation(
            self.evaluation(), recovery_checks=2, reminder_cooldown_minutes=60
        )
        self.assertEqual(len(reminder), 1)

        acknowledged = self.store.acknowledge_alert(
            alert["id"], actor="admin", reason="正在检查邮箱连接"
        )
        self.assertEqual(acknowledged["status"], "acknowledged")
        self.clock.value += timedelta(minutes=61)
        self.assertEqual(
            self.store.apply_evaluation(
                self.evaluation(), recovery_checks=2, reminder_cooldown_minutes=60
            ),
            [],
        )

        self.assertEqual(
            self.store.apply_evaluation(
                self.evaluation(False), recovery_checks=2, reminder_cooldown_minutes=60
            ),
            [],
        )
        recovered = self.store.apply_evaluation(
            self.evaluation(False), recovery_checks=2, reminder_cooldown_minutes=60
        )
        self.assertEqual(len(recovered), 1)
        detail = self.store.get_alert_detail(alert["id"])
        self.assertEqual(detail["alert"]["status"], "resolved")
        self.assertEqual(
            [item["kind"] for item in detail["notifications"]],
            ["triggered", "reminder", "recovered"],
        )

    def test_acknowledgment_validates_actor_and_reason(self):
        self.store.apply_evaluation(self.evaluation(), 2, 60)
        alert_id = self.store.list_alerts(["open"], 1, 20)["alerts"][0]["id"]
        for actor, reason in (("", "valid reason"), ("admin", "x")):
            with self.subTest(actor=actor, reason=reason), self.assertRaises(ValueError):
                self.store.acknowledge_alert(alert_id, actor, reason)

    def test_alert_counts_keep_acknowledged_alerts_active(self):
        self.store.apply_evaluation(self.evaluation(), 2, 60)
        critical = self.store.list_alerts(["open"], 1, 20)["alerts"][0]
        self.store.acknowledge_alert(critical["id"], "admin", "正在检查邮箱连接")
        warning = RuleEvaluation(
            rule_key="knowledge.rebuild_failed",
            active=True,
            severity="warning",
            title="知识库重建失败",
            summary="最近一次知识库重建失败",
            current_value={},
            threshold={},
        )
        self.store.apply_evaluation(warning, 2, 60)

        counts = self.store.alert_counts()

        self.assertEqual(
            counts,
            {
                "open": 1,
                "acknowledged": 1,
                "resolved": 0,
                "active": 2,
                "critical": 1,
                "warning": 1,
            },
        )

    def test_notification_claim_is_exclusive_and_expired_claim_is_recoverable(self):
        self.store.apply_evaluation(self.evaluation(), 2, 60)
        first = self.store.claim_notifications("worker-1", limit=10, lease_seconds=30)
        second = self.store.claim_notifications("worker-2", limit=10, lease_seconds=30)
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])

        self.clock.value += timedelta(seconds=31)
        reclaimed = self.store.claim_notifications("worker-2", limit=10, lease_seconds=30)
        self.assertEqual([item.id for item in reclaimed], [first[0].id])

    def test_failed_notification_uses_backoff_before_becoming_claimable(self):
        self.store.apply_evaluation(self.evaluation(), 2, 60)
        item = self.store.claim_notifications("worker", 1, 30)[0]
        self.store.complete_notification(
            item.id,
            ok=False,
            response_code=503,
            error_code="http_error",
            safe_summary="DingTalk unavailable",
            retry_delays_seconds=[60, 300],
        )

        self.assertEqual(self.store.claim_notifications("worker-2", 1, 30), [])
        self.clock.value += timedelta(seconds=60)
        retry = self.store.claim_notifications("worker-2", 1, 30)
        self.assertEqual(len(retry), 1)
        self.assertEqual(retry[0].id, item.id)

    def test_test_notification_can_exist_without_alert(self):
        notification_id = self.store.queue_test_notification({"title": "测试通知"})
        item = self.store.claim_notifications("worker", 1, 30)[0]
        self.assertEqual(item.id, notification_id)
        self.assertIsNone(item.alert_id)
        self.assertEqual(item.kind, "test")


if __name__ == "__main__":
    unittest.main()
