import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.health_reporting import HealthReporter, classify_error
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.monitoring_store import MonitoringStore


def http_error(status, body="error"):
    request = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    response = httpx.Response(status, text=body, request=request)
    return httpx.HTTPStatusError("request failed", request=request, response=response)


class ErrorClassifierTests(unittest.TestCase):
    def test_classifies_network_and_provider_errors(self):
        cases = [
            (httpx.TimeoutException("slow"), "timeout", None, False),
            (httpx.ConnectError("offline"), "connection_error", None, False),
            (http_error(401), "authentication_failed", 401, True),
            (http_error(402), "quota_exhausted", 402, True),
            (http_error(403), "access_denied", 403, True),
            (http_error(429, "rate limit exceeded"), "rate_limited", 429, False),
            (
                http_error(429, "insufficient balance / quota exhausted"),
                "quota_exhausted",
                429,
                True,
            ),
            (http_error(503), "provider_unavailable", 503, False),
            (ValueError("invalid JSON object"), "invalid_response", None, False),
            (RuntimeError("unknown"), "unexpected_error", None, False),
        ]
        for error, code, status, access_or_quota in cases:
            with self.subTest(code=code):
                result = classify_error(error)
                self.assertEqual(result.code, code)
                self.assertEqual(result.http_status, status)
                self.assertEqual(result.access_or_quota, access_or_quota)

    def test_hostile_provider_body_is_reduced_to_bounded_safe_summary(self):
        secret = "sk-secret-value"
        webhook = "https://oapi.dingtalk.com/robot/send?access_token=private"
        email = "customer@example.com"
        body = f"quota {secret} {webhook} {email} customer complaint " * 3000

        result = classify_error(http_error(429, body))

        self.assertLessEqual(len(result.safe_summary), 300)
        self.assertNotIn(secret, result.safe_summary)
        self.assertNotIn(webhook, result.safe_summary)
        self.assertNotIn(email, result.safe_summary)
        self.assertNotIn("customer complaint", result.safe_summary)


class BrokenStore:
    def record_event(self, *args, **kwargs):
        raise RuntimeError("database offline")


class HealthReporterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = EmailDB(str(Path(self.temp.name) / "health.db"))
        self.store = MonitoringStore(self.db)
        self.reporter = HealthReporter(self.store)

    def tearDown(self):
        self.db.conn.close()
        self.temp.cleanup()

    def events(self):
        return self.store.recent_events(component="llm", operation="intent")

    def test_track_records_one_logical_success(self):
        result = self.reporter.track("llm", "intent", lambda: "ok", provider="deepseek")

        self.assertEqual(result, "ok")
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.events()[0]["outcome"], "success")

    def test_track_records_one_failure_and_preserves_original_exception(self):
        original = httpx.TimeoutException("slow")

        with self.assertRaises(httpx.TimeoutException) as raised:
            self.reporter.track(
                "llm",
                "intent",
                lambda: (_ for _ in ()).throw(original),
                provider="deepseek",
            )

        self.assertIs(raised.exception, original)
        events = self.events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["outcome"], "failure")
        self.assertEqual(events[0]["error_code"], "timeout")

    def test_track_async_records_final_outcome_once(self):
        async def success():
            return "ok"

        result = asyncio.run(
            self.reporter.track_async("llm", "intent", success, provider="deepseek")
        )

        self.assertEqual(result, "ok")
        self.assertEqual(len(self.events()), 1)

    def test_reporting_failure_never_changes_business_result_or_exception(self):
        reporter = HealthReporter(BrokenStore())
        original = ValueError("business failure")
        with self.assertLogs("email_agent", level="WARNING"):
            self.assertEqual(reporter.track("llm", "intent", lambda: 42), 42)
            with self.assertRaises(ValueError) as raised:
                reporter.track("llm", "intent", lambda: (_ for _ in ()).throw(original))
        self.assertIs(raised.exception, original)


if __name__ == "__main__":
    unittest.main()
