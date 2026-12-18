import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.monitoring_service import MonitoringService
from email_agent.domain.monitoring import RuleEvaluation
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.dingtalk import DingTalkResult
from email_agent.infrastructure.monitoring_store import MonitoringStore


class MutableClock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


class NoopEngine:
    def __init__(self):
        self.calls = 0

    def evaluate_and_persist(self, now=None):
        self.calls += 1
        return []


class FakeNotifier:
    def __init__(self, configured=True, results=None):
        self._configured = configured
        self.results = list(results or [])
        self.messages = []

    @property
    def configured(self):
        return self._configured

    def send(self, message):
        self.messages.append(message)
        if self.results:
            return self.results.pop(0)
        return DingTalkResult(True, 200, "", "钉钉通知已发送")


class MonitoringServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = EmailDB(str(Path(self.temp.name) / "monitor.db"))
        self.clock = MutableClock(datetime(2026, 9, 29, 9, 0, 0))
        self.store = MonitoringStore(self.db, clock=self.clock)
        self.engine = NoopEngine()
        self.notifier = FakeNotifier()
        self.service = MonitoringService(
            self.engine,
            self.store,
            self.notifier,
            {"dashboard_base_url": "http://127.0.0.1:8765"},
            clock=self.clock,
            worker_id="monitor-a",
        )

    def tearDown(self):
        self.db.conn.close()
        self.temp.cleanup()

    @staticmethod
    def evaluation(active=True):
        return RuleEvaluation(
            rule_key="imap.consecutive_failures",
            active=active,
            severity="critical",
            title="连续收信失败",
            summary="连续失败 3 次" if active else "收信已恢复",
            current_value={"consecutive_failures": 3 if active else 0},
            threshold={"consecutive_failures": 3},
        )

    def test_normal_run_evaluates_sends_and_reports_safe_summary(self):
        self.store.apply_evaluation(self.evaluation(), 2, 60)

        result = self.service.run_once()

        self.assertEqual(self.engine.calls, 1)
        self.assertEqual(result["sent"], 1)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(self.notifier.messages[0]["title"], "连续收信失败")
        text = self.notifier.messages[0]["text"]
        self.assertIn("critical", text)
        self.assertIn("consecutive_failures", text)
        self.assertIn("http://127.0.0.1:8765/monitoring", text)
        heartbeat = self.store.get_heartbeat("monitor")
        self.assertEqual(heartbeat["last_status"], "success")

    def test_unconfigured_channel_leaves_regular_notifications_pending(self):
        self.store.apply_evaluation(self.evaluation(), 2, 60)
        service = MonitoringService(
            self.engine,
            self.store,
            FakeNotifier(configured=False),
            {},
            clock=self.clock,
            worker_id="monitor-b",
        )

        result = service.run_once()

        self.assertFalse(result["configured"])
        self.assertEqual(result["claimed"], 0)
        self.assertEqual(
            self.db.conn.execute("SELECT status FROM alert_notifications").fetchone()[0],
            "pending",
        )

    def test_disabled_monitoring_does_not_evaluate_or_send(self):
        self.store.apply_evaluation(self.evaluation(), 2, 60)
        service = MonitoringService(
            self.engine,
            self.store,
            self.notifier,
            {"enabled": False},
            clock=self.clock,
            worker_id="monitor-disabled",
        )

        result = service.run_once()

        self.assertEqual(
            result,
            {
                "ok": True,
                "enabled": False,
                "configured": False,
                "evaluated": 0,
                "claimed": 0,
                "sent": 0,
                "failed": 0,
                "cleanup": {"health_events": 0, "notifications": 0},
            },
        )
        self.assertEqual(self.engine.calls, 0)
        self.assertEqual(self.notifier.messages, [])

    def test_trigger_reminder_and_recovery_are_delivered_once(self):
        self.store.apply_evaluation(self.evaluation(), 2, 60)
        self.service.run_once()
        self.clock.value += timedelta(minutes=61)
        self.store.apply_evaluation(self.evaluation(), 2, 60)
        self.service.run_once()
        self.store.apply_evaluation(self.evaluation(False), 2, 60)
        self.store.apply_evaluation(self.evaluation(False), 2, 60)
        self.service.run_once()

        self.assertEqual(len(self.notifier.messages), 3)
        self.assertIn("触发", self.notifier.messages[0]["text"])
        self.assertIn("提醒", self.notifier.messages[1]["text"])
        self.assertIn("恢复", self.notifier.messages[2]["text"])

    def test_failed_delivery_is_persisted_for_later_retry(self):
        self.store.apply_evaluation(self.evaluation(), 2, 60)
        failure = DingTalkResult(False, 503, "http_error", "钉钉服务暂时不可用")
        service = MonitoringService(
            self.engine,
            self.store,
            FakeNotifier(results=[failure]),
            {"notification_retry_delays_seconds": [60]},
            clock=self.clock,
            worker_id="monitor-c",
        )

        result = service.run_once()

        self.assertEqual(result["failed"], 1)
        row = self.db.conn.execute(
            "SELECT status, error_code, next_attempt_at FROM alert_notifications"
        ).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error_code"], "http_error")
        self.assertTrue(row["next_attempt_at"])

    def test_test_notification_has_no_business_alert(self):
        result = self.service.send_test_notification()

        self.assertTrue(result["ok"])
        row = self.db.conn.execute(
            "SELECT alert_id, kind, status FROM alert_notifications"
        ).fetchone()
        self.assertIsNone(row["alert_id"])
        self.assertEqual(row["kind"], "test")
        self.assertEqual(row["status"], "sent")
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM monitor_alerts").fetchone()[0], 0
        )

    def test_test_notification_does_not_claim_pending_business_alerts(self):
        self.store.apply_evaluation(self.evaluation(), 2, 60)

        result = self.service.send_test_notification()

        self.assertTrue(result["ok"])
        rows = self.db.conn.execute(
            "SELECT kind, status FROM alert_notifications ORDER BY created_at, id"
        ).fetchall()
        self.assertEqual(
            {(row["kind"], row["status"]) for row in rows},
            {("triggered", "pending"), ("test", "sent")},
        )

    def test_unconfigured_test_notification_does_not_create_records(self):
        service = MonitoringService(
            self.engine,
            self.store,
            FakeNotifier(configured=False),
            {},
            clock=self.clock,
        )
        result = service.send_test_notification()
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "not_configured")
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM alert_notifications").fetchone()[0], 0
        )

    def test_active_lease_cannot_be_claimed_by_second_service(self):
        self.store.apply_evaluation(self.evaluation(), 2, 60)
        self.store.claim_notifications("monitor-a", limit=1, lease_seconds=60)
        second_notifier = FakeNotifier()
        second = MonitoringService(
            self.engine,
            self.store,
            second_notifier,
            {},
            clock=self.clock,
            worker_id="monitor-b",
        )

        result = second.run_once()

        self.assertEqual(result["claimed"], 0)
        self.assertEqual(second_notifier.messages, [])

    def test_run_cleans_expired_events_and_completed_notifications(self):
        self.store.record_event("imap", "ingest", "success")
        notification_id = self.store.queue_test_notification({"title": "old"})
        item = self.store.claim_notifications("old-worker", 1, 30)[0]
        self.store.complete_notification(item.id, ok=True)
        self.assertEqual(item.id, notification_id)
        self.clock.value += timedelta(days=91)

        result = self.service.run_once()

        self.assertEqual(result["cleanup"], {"health_events": 1, "notifications": 1})

    def test_summary_and_delegated_alert_operations_hide_configuration(self):
        self.store.apply_evaluation(self.evaluation(), 2, 60)
        alert = self.store.list_alerts(["open"], 1, 20)["alerts"][0]

        summary = self.service.summary()
        listed = self.service.list_alerts(["open"], 1, 20)
        detail = self.service.alert_detail(alert["id"])
        acknowledged = self.service.acknowledge(alert["id"], "admin", "正在检查邮箱连接")

        self.assertEqual(summary["alerts"]["open"], 1)
        self.assertTrue(summary["dingtalk"]["configured"])
        self.assertNotIn("webhook", str(summary).lower())
        self.assertEqual(listed["total"], 1)
        self.assertEqual(detail["alert"]["id"], alert["id"])
        self.assertEqual(acknowledged["status"], "acknowledged")

    def test_acknowledged_alert_remains_in_active_and_severity_counts(self):
        self.store.apply_evaluation(self.evaluation(), 2, 60)
        alert = self.store.list_alerts(["open"], 1, 20)["alerts"][0]
        self.service.acknowledge(alert["id"], "admin", "正在检查邮箱连接")

        summary = self.service.summary()

        self.assertEqual(summary["alerts"]["open"], 0)
        self.assertEqual(summary["alerts"]["acknowledged"], 1)
        self.assertEqual(summary["alerts"]["active"], 1)
        self.assertEqual(summary["alerts"]["critical"], 1)


if __name__ == "__main__":
    unittest.main()
