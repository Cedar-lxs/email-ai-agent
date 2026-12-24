import asyncio
import logging
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.email_service import EmailAgent
from email_agent.domain.models import IntentResult, RetrievalQuery
from email_agent.infrastructure.web_search import TavilyWebSearchClient
from email_agent.web.routes.settings import _public_settings


class WebSearchTests(unittest.TestCase):
    @staticmethod
    def response(payload, status=200):
        return httpx.Response(
            status, json=payload, request=httpx.Request("POST", "https://api.tavily.com/search")
        )

    def test_tavily_basic_search_uses_only_public_terms_and_maps_results(self):
        with patch.dict(os.environ, {"TAVILY_API_KEY": "  test-key  "}, clear=True):
            client = TavilyWebSearchClient({"enabled": True, "max_results": 3})
        payload = {
            "query": "network troubleshooting",
            "answer": "Not a source",
            "results": [
                {
                    "title": "Network troubleshooting guide",
                    "content": "Check physical links and DHCP settings.",
                    "raw_content": "Full page must stay out of context",
                    "url": "https://example.com/guide?customer=PRIVATE#fragment",
                    "score": 0.9,
                }
            ],
        }
        with patch("email_agent.infrastructure.web_search.httpx.post") as post:
            post.return_value = self.response(payload)
            results = client.search("general network troubleshooting user@example.org")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].title, "Network troubleshooting guide")
        self.assertEqual(results[0].snippet, "Check physical links and DHCP settings.")
        self.assertEqual(results[0].url, "https://example.com/guide")
        self.assertEqual(post.call_args.args[0], "https://api.tavily.com/search")
        options = post.call_args.kwargs
        self.assertEqual(options["headers"]["Authorization"], "Bearer test-key")
        self.assertEqual(options["json"]["query"], "network troubleshooting")
        self.assertEqual(options["json"]["max_results"], 3)
        self.assertEqual(options["json"]["search_depth"], "basic")
        self.assertFalse(options["json"]["include_answer"])
        self.assertFalse(options["json"]["include_raw_content"])
        self.assertNotIn("test-key", str(options["json"]))

    def test_missing_key_disabled_or_mismatched_config_never_sends_requests(self):
        cases = [
            ({"enabled": True}, {"BOCHA_API_KEY": "old-secret"}),
            ({"enabled": False}, {"TAVILY_API_KEY": "test-key"}),
            ({"enabled": True, "provider": "bocha"}, {"TAVILY_API_KEY": "test-key"}),
            ({"enabled": True, "api_key_env": "AI_API_KEY"}, {"AI_API_KEY": "private"}),
            ({"enabled": True, "api_base": "https://example.org"}, {"TAVILY_API_KEY": "test-key"}),
        ]
        for config, env in cases:
            with self.subTest(config=config), patch.dict(os.environ, env, clear=True):
                client = TavilyWebSearchClient(config)
                with patch("email_agent.infrastructure.web_search.httpx.post") as post:
                    self.assertFalse(client.available)
                    self.assertEqual(client.search("DHCP"), [])
                    post.assert_not_called()

    def test_settings_show_search_readiness_without_disclosing_credentials(self):
        for key, ready in (("test-secret", True), ("", False)):
            with self.subTest(ready=ready), patch.dict(os.environ, {"TAVILY_API_KEY": key}):
                config = {"enabled": True}
                agent = SimpleNamespace(
                    config={"web_search": config},
                    web_search=TavilyWebSearchClient(config),
                    db=SimpleNamespace(get_setting=lambda key, default: default),
                )
                settings = _public_settings(agent)["web_search"]
                self.assertEqual(settings["provider"], "tavily")
                self.assertEqual(settings["api_key_env"], "TAVILY_API_KEY")
                self.assertIs(settings["available"], ready)
                self.assertNotIn("test-secret", str(settings))
                self.assertFalse(settings["auto_send_low_risk"])

    def test_client_retries_transient_http_failure(self):
        client = TavilyWebSearchClient({"enabled": True, "retries": 1})
        client.api_key = "test-key"
        page = {"title": "Guide", "content": "Check links.", "url": "https://example.com"}
        success = self.response({"results": [page]})
        for failure in (httpx.TimeoutException("slow"), self.response({}, 503)):
            with patch(
                "email_agent.infrastructure.web_search.httpx.post", side_effect=[failure, success]
            ) as post:
                self.assertEqual(len(client.search("network issue")), 1)
                self.assertEqual(post.call_count, 2)

    def test_auth_and_quota_errors_do_not_retry_or_leak_provider_details(self):
        client = TavilyWebSearchClient({"enabled": True, "retries": 2})
        client.api_key = "test-key"
        for status in (400, 401, 403, 429, 432, 433):
            with self.subTest(status=status), patch(
                "email_agent.infrastructure.web_search.httpx.post"
            ) as post:
                post.return_value = self.response({"detail": "PRIVATE"}, status)
                with self.assertRaises(RuntimeError) as failure:
                    client.search("DHCP")
                self.assertEqual(post.call_count, 1)
                self.assertNotIn("PRIVATE", str(failure.exception))

    def test_client_skips_unsafe_or_malformed_results_and_caps_content(self):
        client = TavilyWebSearchClient({"enabled": True, "max_results": 5})
        client.api_key = "test-key"
        bad_urls = [
            "http://example.com",
            "https://facebook.com/post",
            "https://a:b@test.org",
            "https://[invalid",
        ]
        pages = [{"title": "Bad", "content": "Unsafe", "url": url} for url in bad_urls]
        pages.append({"title": "OK", "content": "x" * 2000, "url": "https://example.com/ok"})
        with patch("email_agent.infrastructure.web_search.httpx.post") as post:
            post.return_value = self.response({"results": pages})
            results = client.search("network issue")
            self.assertEqual([r.url for r in results], ["https://example.com/ok"])
            self.assertEqual(len(results[0].snippet), 1200)
            for data in ([], {"results": {}}, {"results": [None, {"title": []}]}):
                post.return_value = self.response(data)
                self.assertEqual(client.search("network issue"), [])

    def test_web_search_safety_policy_allows_low_risk_models_and_rejects_high_risk_actions(self):
        agent = EmailAgent.__new__(EmailAgent)
        agent.web_search = SimpleNamespace(available=True)
        agent.web_search_config = {
            "allowed_intents": ["安装配置", "使用指导", "故障排查", "网络连接", "其他技术问题"],
        }
        safe_intent = IntentResult("网络连接", "neutral", "low", "general network issue", [], False)
        self.assertTrue(
            agent._can_use_web_search(safe_intent, RetrievalQuery("Cannot connect to network"))
        )
        self.assertTrue(
            agent._can_use_web_search(
                safe_intent, RetrievalQuery("GPS208 cannot connect", identifiers=("gps208",))
            )
        )
        self.assertFalse(
            agent._can_use_web_search(safe_intent, RetrievalQuery("How to factory reset device"))
        )
        self.assertFalse(
            agent._can_use_web_search(
                IntentResult("业务问题", "neutral", "low", "order question", [], False),
                RetrievalQuery("order question"),
            )
        )

    def test_web_search_safety_ignores_label_only_poe_when_customer_text_is_low_risk(self):
        agent = EmailAgent.__new__(EmailAgent)
        agent.web_search = SimpleNamespace(available=True)
        agent.web_search_config = {"allowed_intents": ["网络连接"]}
        safe_intent = IntentResult("网络连接", "neutral", "low", "offline", [], False)

        self.assertTrue(
            agent._can_use_web_search(
                safe_intent,
                RetrievalQuery(
                    "Cannot connect to network",
                    subject="Switch offline",
                    keywords=("GPS208 PoE Switch", "非管理型交换机"),
                    identifiers=("gps208",),
                ),
            )
        )

    def test_unknown_non_business_intent_is_normalized_to_other_technical(self):
        agent = EmailAgent.__new__(EmailAgent)
        agent.web_search_config = {"allowed_intents": ["其他技术问题"]}
        technical = IntentResult("其他", "neutral", "low", "unknown technical issue", [], True)
        self.assertEqual(
            agent._normalize_intent(technical, "The network connection is intermittent").intent,
            "其他技术问题",
        )
        business = IntentResult("其他", "neutral", "low", "quote request", [], True)
        self.assertEqual(agent._normalize_intent(business, "Please send a quote").intent, "其他")
        risky = IntentResult("其他", "neutral", "low", "reset request", [], True)
        self.assertEqual(agent._normalize_intent(risky, "Need factory reset steps").intent, "其他")

    def test_low_risk_technical_needs_human_flag_can_use_fallback(self):
        agent = EmailAgent.__new__(EmailAgent)
        agent.config = {"workflow": {"always_human_types": ["业务问题"]}}
        agent.web_search_config = {"allowed_intents": ["网络连接", "其他技术问题"]}
        technical = IntentResult("网络连接", "neutral", "low", "connection issue", [], True)
        self.assertFalse(agent._needs_human(technical, "Cannot connect to network"))
        self.assertTrue(agent._needs_human(technical, "Need a factory reset"))
        business = IntentResult("业务问题", "neutral", "low", "order", [], False)
        self.assertTrue(agent._needs_human(business, "order status"))

    def test_web_search_query_redacts_contact_and_order_data(self):
        query = RetrievalQuery(
            "Network issue for order AB-12345, call +1 415 555 0123", subject="user@example.com"
        )
        redacted = EmailAgent._web_search_query(query)
        self.assertNotIn("example.com", redacted)
        self.assertNotIn("AB-12345", redacted)
        self.assertNotIn("415", redacted)

    def test_search_request_and_audit_share_only_public_terms(self):
        agent = EmailAgent.__new__(EmailAgent)
        agent.web_search = TavilyWebSearchClient({"enabled": True})
        agent.web_search.api_key = "fake-key"
        agent.logger = logging.getLogger("test.web_search")
        query = RetrievalQuery(
            subject="张三 GS105 设备离线，邮箱zhang@example.org 手机13800138000",
            text=(
                "VLAN 连接失败。订单号：AB-12345，序列号 GPS20826052504675，设备ID：GS108，"
                "MAC 00:AA:BB:CC:DD:EE, IP 192.168.1.22, 2001:db8::42, "
                "https://internal.example/path?token=PrivateKey, contact Alice Smith, "
                "SN: ABC123, +1 (415) 555-0199. API Key: GPS210"
            ),
            summary="PrivateSite visible near the device",
            identifiers=("ID-7788", "pc1049", "GPS208"),
            keywords=("case-Customer888.pdf", "192.168.1.22", "DHCP"),
        )
        response = {
            "results": [
                {
                    "title": "Network guide",
                    "content": "Check VLAN settings.",
                    "url": "https://example.com/guide?token=PrivateKey#unneeded",
                }
            ]
        }
        with patch("email_agent.infrastructure.web_search.httpx.post") as post:
            post.return_value.json.return_value = response
            _, trace = agent._search_web_context(query)
        sent = post.call_args.kwargs["json"]["query"]
        self.assertEqual(sent, trace["query"])
        self.assertEqual(trace["provider"], "tavily")
        for term in ("GS105", "GPS208", "VLAN", "DHCP", "离线"):
            self.assertIn(term, sent)
        for secret in (
            "张三",
            "zhang",
            "138001",
            "AB-12345",
            "GPS208260",
            "GS108",
            "00:AA",
            "192.168",
            "2001:",
            "internal.example",
            "Alice",
            "ABC123",
            "415",
            "GPS210",
            "PrivateSite",
            "ID-7788",
            "pc1049",
            "Customer888",
            "PrivateKey",
            "unneeded",
        ):
            with self.subTest(secret=secret):
                self.assertNotIn(secret.casefold(), str(trace).casefold())
        self.assertEqual(trace["hits"][0]["source"], "https://example.com/guide")

    def test_direct_client_does_not_send_customer_text(self):
        client = TavilyWebSearchClient({"enabled": True})
        client.api_key = "fake-key"
        with patch("email_agent.infrastructure.web_search.httpx.post") as post:
            post.return_value.json.return_value = {}
            client.search("GPS208 offline, 工单编号: CASE-8842, phone 010-55555555, Bob Smith")
            sent = post.call_args.kwargs["json"]["query"]
            self.assertEqual(sent.split(), ["GPS208", "offline"])

    def test_safe_terms_keep_models_and_technical_symptoms_without_free_text(self):
        for question, terms in (
            ("客户王先生问 P3811 当前固件版本 V6.71 如何查看？", ("P3811", "固件版本", "V6.71")),
            (
                "客户王先生的 GPOE208 交换机 PoE 供电功率是多少瓦？",
                ("GPOE208", "交换机", "供电", "功率"),
            ),
            (
                "客户王先生: GS105 intermittent packet loss and slow Ethernet link",
                ("GS105", "packet loss", "ethernet"),
            ),
            (
                "客户王先生: How to check the TL-SG108E firmware version?",
                ("TL-SG108E", "firmware", "version"),
            ),
        ):
            with self.subTest(question=question):
                sent = EmailAgent._web_search_query(RetrievalQuery(question))
                self.assertNotIn("王先生", sent)
                for term in terms:
                    self.assertIn(term.casefold(), sent.casefold())

    def test_models_in_private_identifier_fields_never_become_search_terms(self):
        for field in (
            "Device_ID",
            "Serial No.",
            "device-id",
            "S/N",
            "Ticket ID",
            "订单号",
            "设备 ID",
            "工单号",
        ):
            with self.subTest(field=field):
                query = RetrievalQuery(f"{field}: GS108, GS105 offline")
                self.assertEqual(EmailAgent._web_search_query(query), "GS105 offline")

    def test_public_model_families_from_the_switch_catalog_are_preserved(self):
        for model in ("GF124", "GFS226", "IPS105", "HY-GPS424", "HY-POE424G", "P3811"):
            with self.subTest(model=model):
                self.assertEqual(
                    EmailAgent._web_search_query(RetrievalQuery(f"{model} offline")),
                    f"{model} offline",
                )

    def test_empty_public_query_never_invokes_search_or_http(self):
        text = "王先生 alice@example.com 13800138000 SN: AB1234 设备ID：GS108"
        agent = EmailAgent.__new__(EmailAgent)
        agent.web_search = SimpleNamespace(available=True, search=Mock(return_value=[]))
        agent.web_search_config = {"allowed_intents": ["网络连接"]}
        intent = IntentResult("网络连接", "neutral", "low", "", [], False)
        query = RetrievalQuery(text)
        self.assertFalse(agent._can_use_web_search(intent, query))
        context, trace = asyncio.run(agent._search_web_context_async(query))
        self.assertEqual(context, "")
        self.assertFalse(trace["query"])
        agent.web_search.search.assert_not_called()

        client = TavilyWebSearchClient({"enabled": True})
        client.api_key = "fake-key"
        with patch("email_agent.infrastructure.web_search.httpx.post") as post:
            self.assertEqual(client.search(text), [])
        post.assert_not_called()

    def test_search_failures_never_echo_provider_details(self):
        client = TavilyWebSearchClient({"enabled": True, "retries": 0})
        client.api_key = "fake-key"
        agent = EmailAgent.__new__(EmailAgent)
        agent.web_search = client
        agent.logger = logging.getLogger("test.web_search")
        leak = "PrivateAuthorization=abcdef"
        with patch(
            "email_agent.infrastructure.web_search.httpx.post",
            side_effect=httpx.TimeoutException(leak),
        ):
            with self.assertRaises(RuntimeError) as error:
                client.search("network error")
            with self.assertLogs(agent.logger, level="WARNING") as captured:
                _, trace = agent._search_web_context(RetrievalQuery("network error"))
        self.assertNotIn(leak, str(error.exception))
        self.assertNotIn(leak, str(captured.output))
        self.assertNotIn(leak, str(trace))

    def test_external_results_are_formatted_and_traced(self):
        agent = EmailAgent.__new__(EmailAgent)
        agent.web_search = SimpleNamespace(
            search=lambda query: [
                SimpleNamespace(
                    title="Guide", snippet="Check the cable.", url="https://example.com/guide"
                )
            ]
        )
        agent.logger = SimpleNamespace(warning=lambda *_args, **_kwargs: None)
        context, trace = agent._search_web_context(RetrievalQuery("general connection issue"))
        self.assertIn("External general reference", context)
        self.assertEqual(trace["mode"], "web_search_fallback")
        self.assertTrue(trace["hits"][0]["external"])

    def test_async_external_results_are_formatted_and_traced(self):
        agent = EmailAgent.__new__(EmailAgent)
        agent.web_search = SimpleNamespace(
            search=lambda query: [
                SimpleNamespace(
                    title="Guide", snippet="Check the cable.", url="https://example.com/guide"
                )
            ]
        )
        agent.logger = SimpleNamespace(warning=lambda *_args, **_kwargs: None)
        context, trace = asyncio.run(
            agent._search_web_context_async(RetrievalQuery("general connection issue"))
        )
        self.assertIn("External general reference", context)
        self.assertEqual(trace["mode"], "web_search_fallback")


if __name__ == "__main__":
    unittest.main()
