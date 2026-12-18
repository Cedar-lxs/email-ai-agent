"""仅在内存中拦截请求，校验群通知的投递目标、重定向和回执。"""

import logging
import sys
import unittest
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.infrastructure.dingtalk import DingTalkNotifier

HOOK = "https://oapi.dingtalk.com/robot/send?access_token=sample-token_123"


class DingTalkTransportTests(unittest.TestCase):
    def make_client(self, handler, **options):
        client = httpx.Client(transport=httpx.MockTransport(handler), **options)
        self.addCleanup(client.close)
        return client

    def test_invalid_destination_never_receives_a_request(self):
        calls = []

        def accept(request):
            calls.append(request)
            return httpx.Response(200, json={"errcode": 0})

        client = self.make_client(accept)
        for url in (
            HOOK.replace("https", "http"),
            HOOK.replace(".com/", ".com.attacker.invalid/"),
            HOOK.replace(".com/", ".com@attacker.invalid/"),
            HOOK.replace("oapi", "user@oapi"),
            HOOK.replace(".com/", ".com:444/"),
            HOOK.replace("/robot/", "/other/../robot/"),
            HOOK.replace("oapi", "oa\npi"),
            HOOK.split("?")[0],
            HOOK.split("=")[0] + "=",
            HOOK.split("=")[0] + "=%20",
            HOOK + " ",
            HOOK + "#fragment",
            HOOK + "&access_token=other",
            HOOK + "&access%5Ftoken=other",
            HOOK + "&timestamp=10&sign=old",
            HOOK + "%26access_token%3Dother",
        ):
            with self.subTest(url=url):
                notifier = DingTalkNotifier(url, client=client)
                result = notifier.send({"text": "测试"})
                self.assertFalse(notifier.configured)
                self.assertFalse(result.ok)
                self.assertNotIn("sample-token", repr(result))
        self.assertEqual(calls, [])

    def test_injected_client_cannot_follow_a_redirect_to_another_host(self):
        hosts = []

        def redirect(request):
            hosts.append(request.url.host)
            if len(hosts) == 1:
                return httpx.Response(307, headers={"Location": "https://elsewhere.invalid/"})
            return httpx.Response(200, json={"errcode": 0})

        notifier = DingTalkNotifier(
            HOOK, client=self.make_client(redirect, follow_redirects=True), retries=0
        )
        self.assertFalse(notifier.send({"text": "测试"}).ok)
        self.assertEqual(hosts, ["oapi.dingtalk.com"])

    def test_send_once_never_replays_a_test_on_unknown_outcome(self):
        for outcome in ("read_timeout", "invalid_response", "http_error", "business_error"):
            with self.subTest(outcome=outcome):
                requests = []

                def unknown(request):
                    requests.append(request)
                    if len(requests) > 1:
                        return httpx.Response(200, json={"errcode": 0})
                    if outcome == "read_timeout":
                        raise httpx.ReadTimeout(HOOK, request=request)
                    if outcome == "invalid_response":
                        return httpx.Response(200, content=b"not-json")
                    if outcome == "http_error":
                        return httpx.Response(503)
                    return httpx.Response(200, json={"errcode": 310000})

                notifier = DingTalkNotifier(HOOK, client=self.make_client(unknown), retries=2)
                self.assertTrue(callable(getattr(notifier, "send_once", None)))
                result = notifier.send_once({"text": "测试"})
                self.assertEqual(len(requests), 1)
                self.assertFalse(result.ok)
                self.assertEqual(notifier.retries, 2)
                self.assertNotIn("sample-token", repr(result))

    def test_rejected_or_malformed_receipt_cannot_echo_a_credential(self):
        for code in ("sample-token_123", [HOOK], False, 0.0, None):
            with self.subTest(code=code):
                client = self.make_client(
                    lambda request: httpx.Response(200, json={"errcode": code, "errmsg": HOOK})
                )
                result = DingTalkNotifier(HOOK, client=client, retries=0).send({"text": "测试"})
                self.assertFalse(result.ok)
                self.assertEqual(result.error_code, "invalid_response")
                self.assertNotIn("sample-token", repr(result))

    def test_httpx_request_log_does_not_include_signed_webhook(self):
        client = self.make_client(lambda request: httpx.Response(200, json={"errcode": 0}))
        notifier = DingTalkNotifier(HOOK, secret="sample-secret", client=client)
        with self.assertLogs("httpx", logging.INFO) as captured:
            self.assertTrue(notifier.send({"text": "测试"}).ok)
            client.get("https://example.invalid/ordinary")
        output = "\n".join(captured.output)
        self.assertIn("ordinary", output)
        self.assertNotIn("sample-token", output)
        self.assertNotIn("sign=", output)


if __name__ == "__main__":
    unittest.main()
