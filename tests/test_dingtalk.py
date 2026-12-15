import base64
import hashlib
import hmac
import sys
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.infrastructure.dingtalk import DingTalkNotifier


class FakeResponse:
    def __init__(self, status_code=200, payload=None, json_error=None):
        self.status_code = status_code
        self.payload = payload
        self.json_error = json_error

    def json(self):
        if self.json_error:
            raise self.json_error
        return self.payload


class FakeClient:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class DingTalkNotifierTests(unittest.TestCase):
    def test_optional_secret_adds_documented_signature_and_markdown_payload(self):
        webhook = "https://oapi.dingtalk.com/robot/send?access_token=fake-token"
        client = FakeClient([FakeResponse(payload={"errcode": 0, "errmsg": "ok"})])
        notifier = DingTalkNotifier(
            webhook,
            secret="fake-secret",
            clock_ms=lambda: 1700000000123,
            client=client,
        )

        result = notifier.send({"title": "连续收信失败", "text": "**严重程度**：严重"})

        self.assertTrue(result.ok)
        called_url, kwargs = client.calls[0]
        query = parse_qs(urlparse(called_url).query)
        digest = hmac.new(b"fake-secret", b"1700000000123\nfake-secret", hashlib.sha256).digest()
        expected_sign = base64.b64encode(digest).decode("utf-8")
        self.assertEqual(query["timestamp"], ["1700000000123"])
        self.assertEqual(query["sign"], [expected_sign])
        self.assertEqual(query["access_token"], ["fake-token"])
        self.assertEqual(kwargs["json"]["msgtype"], "markdown")
        self.assertEqual(kwargs["json"]["markdown"]["title"], "连续收信失败")
        self.assertIn("严重程度", kwargs["json"]["markdown"]["text"])
        self.assertEqual(notifier.webhook_url, webhook)

    def test_success_requires_http_success_valid_json_and_zero_errcode(self):
        cases = (
            (FakeResponse(500, {"errcode": 0}), "http_error"),
            (FakeResponse(200, json_error=ValueError("bad json")), "invalid_response"),
            (
                FakeResponse(200, {"errcode": 310000, "errmsg": "keywords not in content"}),
                "dingtalk_310000",
            ),
        )
        for response, expected in cases:
            with self.subTest(expected=expected):
                notifier = DingTalkNotifier(
                    "https://example.invalid/hook",
                    retries=0,
                    client=FakeClient([response]),
                )
                result = notifier.send({"title": "test", "text": "safe"})
                self.assertFalse(result.ok)
                self.assertEqual(result.error_code, expected)
                self.assertNotIn("example.invalid", result.safe_summary)

    def test_timeout_retries_are_bounded_and_url_is_not_leaked(self):
        client = FakeClient(
            [
                httpx.TimeoutException("private https://example.invalid/hook"),
                httpx.TimeoutException("private https://example.invalid/hook"),
                FakeResponse(payload={"errcode": 0}),
            ]
        )
        notifier = DingTalkNotifier("https://example.invalid/hook", retries=1, client=client)

        result = notifier.send({"title": "test", "text": "safe"})

        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, "timeout")
        self.assertEqual(len(client.calls), 2)
        self.assertNotIn("example.invalid", result.safe_summary)

    def test_unconfigured_notifier_returns_safe_result_without_request(self):
        client = FakeClient([])
        notifier = DingTalkNotifier("", client=client)
        self.assertFalse(notifier.configured)

        result = notifier.send({"title": "test", "text": "safe"})

        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, "not_configured")
        self.assertEqual(client.calls, [])

    def test_disabled_notifier_ignores_configured_webhook(self):
        client = FakeClient([])
        notifier = DingTalkNotifier(
            "https://oapi.dingtalk.com/robot/send?access_token=fake-disabled",
            enabled=False,
            client=client,
        )

        result = notifier.send({"title": "test", "text": "test"})

        self.assertFalse(notifier.configured)
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, "not_configured")
        self.assertEqual(client.calls, [])


if __name__ == "__main__":
    unittest.main()
