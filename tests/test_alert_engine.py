import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.alert_engine import AlertEngine

FORMAT = "%Y-%m-%d %H:%M:%S.%f"


class FakeMonitoringStore:
    def __init__(self):
        self.events = []
        self.heartbeats = {}
        self.applied = []

    def add_event(
        self, at, component, operation, outcome, provider="", error_code="", http_status=None
    ):
        self.events.append(
            {
                "id": len(self.events) + 1,
                "occurred_at": at.strftime(FORMAT),
                "component": component,
                "operation": operation,
                "outcome": outcome,
                "provider": provider,
                "error_code": error_code,
                "http_status": http_status,
            }
        )

    def recent_events(self, component=None, operation=None, since=None, provider=None):
        result = []
        for event in self.events:
            occurred = datetime.strptime(event["occurred_at"], FORMAT)
            if component is not None and event["component"] != component:
                continue
            if operation is not None and event["operation"] != operation:
                continue
            if provider is not None and event["provider"] != provider:
                continue
            if since is not None and occurred < since:
                continue
            result.append(dict(event))
        return sorted(result, key=lambda item: (item["occurred_at"], item["id"]))

    def get_heartbeat(self, task_key):
        return self.heartbeats.get(task_key)

    def apply_evaluation(self, evaluation, recovery_checks, reminder_cooldown_minutes):
        self.applied.append((evaluation, recovery_checks, reminder_cooldown_minutes))
        return [f"notification-{len(self.applied)}"]


class FakeMailJobStore:
    def __init__(self, **counts):
        self.counts = {
            "dead_letter_count": 0,
            "awaiting_confirmation_count": 0,
            "oldest_awaiting_minutes": None,
            **counts,
        }

    def get_monitoring_counts(self, now=None):
        return dict(self.counts)


class AlertEngineTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 9, 29, 12, 0, 0)
        self.monitoring = FakeMonitoringStore()
        self.mail = FakeMailJobStore()
        self.engine = AlertEngine(self.monitoring, self.mail, {}, clock=lambda: self.now)

    def _evaluations(self, now=None):
        return {item.rule_key: item for item in self.engine.evaluate_all(now=now or self.now)}

    def test_imap_requires_three_consecutive_failures_and_success_resets(self):
        for minutes in (3, 2):
            self.monitoring.add_event(
                self.now - timedelta(minutes=minutes),
                "imap",
                "ingest",
                "failure",
                error_code="connection_error",
            )
        self.assertFalse(self._evaluations()["imap.consecutive_failures"].active)

        self.monitoring.add_event(
            self.now - timedelta(minutes=1),
            "imap",
            "ingest",
            "failure",
            error_code="timeout",
        )
        result = self._evaluations()["imap.consecutive_failures"]
        self.assertTrue(result.active)
        self.assertEqual(result.current_value["consecutive_failures"], 3)

        self.monitoring.add_event(self.now, "imap", "ingest", "success")
        self.assertFalse(self._evaluations()["imap.consecutive_failures"].active)

    def test_stale_poll_has_initial_grace_and_ignores_future_timestamp(self):
        started = self.now - timedelta(minutes=14, seconds=59)
        self.monitoring.heartbeats["monitor"] = {
            "started_at": started.strftime(FORMAT),
            "first_started_at": started.strftime(FORMAT),
            "succeeded_at": None,
        }
        self.assertFalse(self._evaluations()["mail_poll.stale"].active)

        self.monitoring.heartbeats["monitor"]["first_started_at"] = (
            self.now - timedelta(minutes=15)
        ).strftime(FORMAT)
        self.monitoring.heartbeats["monitor"]["started_at"] = self.now.strftime(FORMAT)
        self.assertTrue(self._evaluations()["mail_poll.stale"].active)

        self.monitoring.heartbeats["mail_poll"] = {
            "started_at": self.now.strftime(FORMAT),
            "succeeded_at": (self.now + timedelta(minutes=2)).strftime(FORMAT),
        }
        result = self._evaluations()["mail_poll.stale"]
        self.assertFalse(result.active)
        self.assertEqual(result.current_value["minutes_since_success"], 0)

    def test_llm_window_enforces_minimum_sample_rate_and_open_boundary(self):
        cutoff = self.now - timedelta(minutes=30)
        self.monitoring.add_event(cutoff, "llm", "reply", "failure", error_code="rate_limited")
        for index, outcome in enumerate(("failure", "failure", "success", "success")):
            self.monitoring.add_event(
                cutoff + timedelta(seconds=index + 1),
                "llm",
                "reply",
                outcome,
                error_code="timeout" if outcome == "failure" else "",
            )
        first = self._evaluations()["llm.failure_rate"]
        self.assertFalse(first.active)
        self.assertEqual(first.current_value["total"], 4)

        self.monitoring.add_event(self.now - timedelta(minutes=1), "llm", "intent", "failure")
        self.monitoring.add_event(self.now, "llm", "intent", "success")
        result = self._evaluations()["llm.failure_rate"]
        self.assertTrue(result.active)
        self.assertEqual(result.current_value["total"], 6)
        self.assertEqual(result.current_value["failure_rate"], 0.5)

    def test_provider_access_or_quota_is_immediate_but_plain_429_is_not(self):
        self.monitoring.add_event(
            self.now - timedelta(minutes=2),
            "llm",
            "reply",
            "failure",
            provider="deepseek",
            error_code="rate_limited",
            http_status=429,
        )
        key = "api.access_or_quota.deepseek"
        self.assertFalse(self._evaluations()[key].active)

        self.monitoring.add_event(
            self.now - timedelta(minutes=1),
            "llm",
            "reply",
            "failure",
            provider="deepseek",
            error_code="quota_exhausted",
            http_status=429,
        )
        self.assertTrue(self._evaluations()[key].active)

        self.monitoring.add_event(
            self.now - timedelta(seconds=30),
            "llm",
            "reply",
            "failure",
            provider="deepseek",
            error_code="rate_limited",
            http_status=429,
        )
        self.assertTrue(self._evaluations()[key].active)

        self.monitoring.add_event(self.now, "llm", "reply", "success", provider="deepseek")
        self.assertFalse(self._evaluations()[key].active)

    def test_provider_alert_includes_multimodal_api_events(self):
        self.monitoring.add_event(
            self.now,
            "multimodal",
            "analysis",
            "failure",
            provider="deepseek-vision",
            error_code="authentication_failed",
            http_status=401,
        )
        result = self._evaluations()["api.access_or_quota.deepseek-vision"]
        self.assertTrue(result.active)

    def test_mail_queue_thresholds_are_inclusive(self):
        self.mail.counts.update(
            {
                "awaiting_confirmation_count": 1,
                "oldest_awaiting_minutes": 10,
                "dead_letter_count": 3,
            }
        )
        results = self._evaluations()
        self.assertTrue(results["smtp.awaiting_confirmation"].active)
        self.assertTrue(results["mail_jobs.dead_letter_count"].active)

    def test_latest_knowledge_rebuild_event_controls_rule(self):
        self.monitoring.add_event(
            self.now - timedelta(minutes=1),
            "knowledge",
            "rebuild",
            "failure",
            error_code="unexpected_error",
        )
        self.assertTrue(self._evaluations()["knowledge.rebuild_failed"].active)
        self.monitoring.add_event(self.now, "knowledge", "rebuild", "success")
        self.assertFalse(self._evaluations()["knowledge.rebuild_failed"].active)

    def test_one_rule_failure_does_not_stop_other_evaluations(self):
        class BrokenMailStore:
            def get_monitoring_counts(self, now=None):
                raise RuntimeError("database unavailable")

        engine = AlertEngine(self.monitoring, BrokenMailStore(), {}, clock=lambda: self.now)
        keys = {item.rule_key for item in engine.evaluate_all()}
        self.assertIn("imap.consecutive_failures", keys)
        self.assertIn("llm.failure_rate", keys)
        self.assertIn("knowledge.rebuild_failed", keys)

    def test_evaluate_and_persist_uses_lifecycle_configuration(self):
        engine = AlertEngine(
            self.monitoring,
            self.mail,
            {"recovery_consecutive_checks": 4, "reminder_cooldown_minutes": 90},
            clock=lambda: self.now,
        )
        result = engine.evaluate_and_persist()

        self.assertEqual(len(result), len(self.monitoring.applied))
        self.assertTrue(self.monitoring.applied)
        self.assertTrue(all(item[1:] == (4, 90) for item in self.monitoring.applied))
        self.assertTrue(all("evaluation" in item for item in result))
        self.assertTrue(all("notification_ids" in item for item in result))


if __name__ == "__main__":
    unittest.main()
