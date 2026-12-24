"""使用模拟来信验证应用识别、检索与草稿，无需连接模型或邮箱。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.mail_retrieval import MailRetrieval
from email_agent.application.reply_review import check_reply
from email_agent.domain.models import IntentResult, KnowledgeHit, ParsedEmail, RetrievalQuery
from email_agent.infrastructure.knowledge.hybrid import HybridKnowledgeRetriever
from email_agent.infrastructure.knowledge.lexical import LexicalKnowledgeRetriever
from email_agent.infrastructure.llm import AIProcessor
from email_agent.infrastructure.mail_sender import normalize_customer_terms
from email_agent.infrastructure.product_index import ProductIndex, ProductRecord


class ProductAppTests(unittest.IsolatedAsyncioTestCase):
    """设备类别和客户实际打开的应用须分开判断。"""

    def setUp(self):
        """准备一个不访问真实服务的分类及模型返回值。"""
        self.ai = AIProcessor({})
        self.intent = IntentResult("安装配置", "neutral", "low", "添加设备", [], False)
        self.raw = json.dumps(
            {
                "intent": "安装配置",
                "needs_human": False,
                "keywords": ["Amitres"],
                "summary": "应用绑定失败",
            }
        )

    def test_intent_recognizes_complete_switch_name_even_without_model(self):
        """完整应用名比前缀优先，包括英文大小写、连写和中文相邻文本。"""
        for text in (
            "Amitres IoT",
            "AMITRES-IOT",
            "AmitresIOT无法添加设备",
            "请问Amitres IOT怎么用",
        ):
            with (
                self.subTest(text=text),
                patch.object(self.ai, "_call_llm", return_value=self.raw) as call,
            ):
                result = self.ai.analyze_intent("App", text)
                self.assertEqual(result.product_app, "Amitres IOT")
                self.assertIn("Amitres IOT", result.keywords)
                self.assertNotIn("Amitres", result.keywords)
                self.assertIn("Amitres IOT", call.call_args.args[0])

    async def test_async_intent_preserves_customer_app_for_mismatch(self):
        """保留用错的应用名，同时明确实际设备应该用什么。"""
        with patch.object(self.ai, "_call_llm_async", new=AsyncMock(return_value=self.raw)):
            result = await self.ai.analyze_intent_async("GS108", "I cannot add it to Amitres.")
            self.assertEqual(result.product_app, "Amitres IOT")
            self.assertIn("Amitres", result.keywords)
            self.assertIn("Amitres IOT", result.keywords)
            self.assertEqual(result.intent, "安装配置")

    def test_camera_or_unknown_is_not_switched_by_substrings_or_quoted_history(self):
        """英文动词 switch、旧引用和相似商标都不能误判交换机。"""
        with patch.object(self.ai, "_call_llm", return_value=self.raw):
            for text in (
                "Amitres",
                "摄像头无法登录",
                "Switch to the Amitres app on my camera.",
                "My camera\n> GS108 switch Amitres IOT",
            ):
                self.assertEqual(self.ai.analyze_intent("", text).product_app, "Amitres")
            for text in (
                "XAmitres",
                "AmitresPro",
                "Which app?",
                "I have a camera and a switch",
                "Amitres or Amitres IOT?",
            ):
                self.assertEqual(self.ai.analyze_intent("", text).product_app, "")

    def test_incorrect_app_in_generated_steps_is_not_just_renamed(self):
        """不能将另一个应用的操作路径简单改名后作为解决方案发给客户。"""
        with patch.object(
            self.ai, "_call_llm", return_value="Use the Amitres APP. Open Camera Settings."
        ) as call:
            result = self.ai.generate_reply(
                "GS108 switch", "Which app?", self.intent, "Amitres IOT"
            )
        self.assertIn("Amitres IOT", result)
        self.assertNotIn("Camera Settings", result)
        self.assertNotIn('overseas management client is "Amitres APP"', call.call_args.args[0])

    async def test_rewrite_cannot_switch_camera_to_iot(self):
        """英文改写也要遵守摄像头应用的名称约束。"""
        with patch.object(
            self.ai,
            "_call_llm_async",
            new=AsyncMock(side_effect=["请在应用中添加设备。", "Use Amitres IOT for the camera."]),
        ) as call:
            result = await self.ai.generate_reply_async(
                "Camera", "Which app?", self.intent, "摄像头"
            )
        self.assertIn("Amitres", result)
        self.assertNotIn("IOT", result)
        self.assertIn("Amitres", call.call_args.args[0])

    def test_an_unidentified_device_requires_clarification(self):
        """无设备依据时不采纳模型随意指定的应用名。"""
        with patch.object(self.ai, "_call_llm", return_value="Use the Amitres app."):
            result = self.ai.generate_reply("App", "Which app do I need?", self.intent, "设备")
        self.assertNotIn("Amitres", result)
        self.assertIn("?", result)

    def test_local_check_stops_wrong_or_conflicting_apps_even_without_model(self):
        """即使关闭模型复核，错配、设备不明和两款应用混用也不可自动发送。"""
        for question, reply in (
            ("My switch", "Use Amitres app."),
            ("Camera", "Use Amitres IoT."),
            ("Amitres IOT", "Open Amitres."),
            ("Which app?", "Open Amitres."),
            ("GS108 cannot bind to Amitres.", "Use Amitres IOT."),
        ):
            with self.subTest(question=question):
                verdict = check_reply(None, question, "check", reply, model_enabled=False)
                self.assertIn("application", verdict["issues"])
        verdict = check_reply(
            None, "Amitres IOT", "switch", "Open Amitres IOT.", model_enabled=False
        )
        self.assertEqual(verdict["issues"], [])

    def test_retrieval_rejects_the_other_app_despite_incorrect_translation(self):
        """检索按本轮原文选择资料，不能把摄像头的配网步骤送入交换机回复。"""
        for incoming, expected, wrong in (
            ("Amitres IOT", "交换机", "摄像头"),
            ("Amitres", "摄像头", "交换机"),
        ):
            engine = Mock(spec=["retrieve"])
            engine.retrieve.return_value = [
                KnowledgeHit("摄像头绑定说明", "摄像头售后知识库.md", "APP", 0.96),
                KnowledgeHit("交换机配置说明", "交换机售后知识库.md", "APP", 0.95),
            ]
            service = MailRetrieval(engine, lambda _: [], None, 3, 0.75)
            email = ParsedEmail("x", incoming, "test@example.org", "", "Cannot add device", "", "")
            result = service.retrieve(
                email,
                "安装配置",
                {"subject": wrong, "body": "绑定失败", "keywords": []},
                None,
                [],
                "",
            )
            self.assertIn(incoming, engine.retrieve.call_args.args[0].keywords)
            self.assertIn(
                expected + "绑定说明" if expected == "摄像头" else expected + "配置说明",
                result.knowledge,
            )
            self.assertNotIn(wrong + "售后知识库", result.knowledge)
            self.assertEqual(result.hit_count, 1)
            self.assertEqual(result.trace["product_app"]["target"], incoming)
            self.assertEqual(len(result.trace["hits"]), 1)

    def test_wrong_product_claim_is_rejected_even_when_app_name_is_spelled_correctly(self):
        """应用名称拼写正确也不能把归属写反。"""
        for question, bad in (
            ("My camera", "Amitres is a switch app."),
            ("GS108", "Amitres IOT is for cameras."),
        ):
            report = check_reply(None, question, "manual", bad, model_enabled=False)
            self.assertIn("application", report["issues"])
            with patch.object(self.ai, "_call_llm", return_value=bad):
                self.assertNotIn(
                    bad, self.ai.generate_reply(question, "Which app?", self.intent, "manual")
                )

    def test_direct_comparison_preserves_the_two_app_names(self):
        """主动比较应用时先说明对应关系，不输出同名的两个产品。"""
        with patch.object(self.ai, "_call_llm", return_value="Both apps are the same."):
            result = self.ai.generate_reply(
                "App", "Amitres or Amitres IoT for my switch?", self.intent, "manual"
            )
        self.assertIn("Amitres IOT is for switches", result)
        self.assertIn("Amitres is for cameras", result)

    def test_model_cannot_omit_iot_during_translation(self):
        """翻译误删后缀时以原文恢复完整的检索词。"""
        raw = json.dumps(
            {
                "subject_zh": "绑定失败",
                "body_zh": "Amitres 不能添加设备",
                "technical_keywords": ["Amitres", "绑定失败"],
            }
        )
        with patch.object(self.ai, "_call_llm", return_value=raw):
            result = self.ai.translate_for_retrieval("App", "Unable to add device to Amitres IOT.")
        self.assertIn("Amitres IOT", result["keywords"])
        self.assertNotIn("Amitres", result["keywords"])
        self.assertIn("Amitres IOT", result["body"])

    def test_filtering_happens_before_top_k_for_both_retrievers(self):
        """共用的绑定关键词不能让错误产品线占用唯一的返回名额。"""
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            for product in ("摄像头", "交换机"):
                (folder / f"{product}.md").write_text(
                    f"# {product}绑定\n如何绑定设备？请确认设备型号。", encoding="utf-8"
                )
            for engine in (
                HybridKnowledgeRetriever(folder, {"min_confidence": 0.1}),
                LexicalKnowledgeRetriever(folder),
            ):
                for name, product in (("Amitres", "摄像头"), ("Amitres IOT", "交换机")):
                    query = RetrievalQuery("如何绑定设备", product_app=name)
                    hits = engine.retrieve(query, 1)
                    self.assertEqual([hit.source for hit in hits], [f"{product}.md"])

    def test_translated_switch_model_must_not_supply_specs_for_camera(self):
        """英文来信只提摄像头时，错误译文中的交换机型号不能带入设备参数。"""
        engine = Mock(spec=["retrieve"])
        engine.retrieve.return_value = [KnowledgeHit("摄像头配网说明", "摄像头.md", "绑定", 0.98)]
        model = ProductRecord("GS108", family="云网管交换机", source="交换机.md")
        service = MailRetrieval(
            engine, lambda s: ["gs108"] if "GS108" in s else [], ProductIndex([model]), 3, 0.75
        )
        email = ParsedEmail(
            "x", "", "user@example.org", "", "My camera is missing in Amitres", "", ""
        )
        ev = service.retrieve(
            email,
            "网络连接",
            {"subject": "离线", "body": "GS108 无法连接", "keywords": []},
            None,
            [],
            "",
        )
        self.assertNotIn("GS108", ev.knowledge)
        self.assertFalse(ev.product_context)

    def test_customer_terms_are_idempotent_and_preserve_both_names(self):
        """不改动人工比较两个应用的说明，泛称按明确设备转换。"""
        text = "Use Amitres for cameras and Amitres IOT for switches."
        self.assertEqual(normalize_customer_terms(text), text)
        for original, expected in (
            ("GS108: WeChat Mini App", "Amitres IOT"),
            ("Camera: 微信小程序", "Amitres"),
        ):
            result = normalize_customer_terms(original)
            self.assertIn(expected, result)
            self.assertEqual(normalize_customer_terms(result), result)
        self.assertNotIn("Amitres", normalize_customer_terms("Open the WeChat Mini Program."))
