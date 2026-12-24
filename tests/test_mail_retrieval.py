"""验证提取出的本地检索资料和外部查询之间的边界。"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.mail_retrieval import MailRetrieval
from email_agent.domain.models import KnowledgeHit, MultimodalObservation, ParsedEmail
from email_agent.infrastructure.knowledge.loaders import KnowledgeBase
from email_agent.infrastructure.product_index import ProductIndex, ProductRecord


class MailRetrievalTests(unittest.TestCase):
    def setUp(self):
        self.retriever = Mock(spec=["retrieve"])
        self.retriever.retrieve.return_value = [
            KnowledgeHit("符合阈值", "manual", "A", 0.75),
            KnowledgeHit("低于阈值", "manual", "B", 0.74),
        ]
        self.service = MailRetrieval(
            retriever=self.retriever,
            extract_identifiers=lambda text: ["x900"] if "X900" in text else [],
            product_index=ProductIndex([ProductRecord(model="X900", management_type="managed")]),
            top_k=4,
            min_confidence=0.75,
        )

    def retrieve(self, context="", observation=None):
        return self.service.retrieve(
            ParsedEmail("m1", "Offline", "example@test", "", "No link", "", ""),
            "网络连接",
            {"subject": "设备离线", "body": "网络中断", "keywords": ["断网"]},
            observation,
            [],
            context,
        )

    def test_registration_delivery_excludes_relogin_and_never_offers_external_account_advice(self):
        """账号邮件未送达时排除验证码登录、设备绑定等词面相关但无关的片段。"""
        email = ParsedEmail(
            "x",
            "Amitres 摄像头注册",
            "sample@example.org",
            "",
            "收不到邮箱验证码，麻烦帮我手动激活账号。",
            "",
            "",
        )
        translated = {"subject": "注册", "body": "收不到验证码", "keywords": []}
        related = KnowledgeHit(
            "注册邮箱收不到验证码时，核对请求时间和投递状态。", "摄像头.md", "注册邮件", 0.85
        )
        wrong = KnowledgeHit("验证码登录后每次还要重新登录。", "摄像头.md", "登录", 0.98)
        self.retriever.retrieve.return_value = [wrong]
        result = self.service.retrieve(email, "故障排查", translated, None, [], "")
        self.assertFalse(result.knowledge)
        self.assertFalse(result.web_query.combined_text)
        self.assertFalse(result.trace["hits"])
        self.retriever.retrieve.return_value = [wrong, related]
        result = self.service.retrieve(email, "故障排查", translated, None, [], "")
        self.assertEqual(result.hit_count, 1)
        self.assertIn("投递状态", result.knowledge)
        self.assertNotIn("重新登录", result.knowledge)

    def test_threshold_applies_to_evidence_and_fallback_trace(self):
        evidence = self.retrieve()
        self.assertEqual(self.retriever.retrieve.call_args.args[1], 4)
        self.assertEqual(evidence.hit_count, 1)
        self.assertIn("符合阈值", evidence.knowledge)
        self.assertNotIn("低于阈值", evidence.knowledge)
        self.assertEqual([hit["section"] for hit in evidence.trace["hits"]], ["A"])
        self.assertFalse(evidence.web_query.combined_text)

    def retrieve_models(
        self, text, observation, *, subject="Offline", translated="", attachment=""
    ):
        catalog = ProductIndex(
            [
                ProductRecord(model="GS105", management_type="unmanaged", versions=["V1.0"]),
                ProductRecord(model="GS108", management_type="unmanaged", versions=["V2.0"]),
            ]
        )
        service = MailRetrieval(self.retriever, KnowledgeBase._identifiers, catalog, 4, 0.75)
        return service.retrieve(
            ParsedEmail("m", subject, "user@example.test", "", text, "", ""),
            "网络连接",
            {"subject": "离线", "body": translated, "keywords": []},
            observation,
            [],
            attachment,
        )

    def test_disjoint_known_models_do_not_mix_product_facts_or_external_advice(self):
        self.retriever.retrieve.return_value = [
            KnowledgeHit("Use the GS108 firmware", "GS108.md", "GS108", 0.98)
        ]
        for subject, body, image in (
            ("GS105 offline", "Device offline", MultimodalObservation(model_numbers=["GS108"])),
            ("Offline", "GS-105", MultimodalObservation(product_identifiers=["GS108"])),
        ):
            with self.subTest(subject=subject):
                evidence = self.retrieve_models(
                    body, image, subject=subject, translated="GS108", attachment="GS108"
                )
                self.assertEqual(evidence.product_conflicts, ["product_conflict"])
                self.assertEqual(evidence.hit_count, 0)
                self.assertEqual(evidence.trace["hits"], [])
                self.assertEqual(evidence.product_context, "")
                self.assertFalse(evidence.web_query.combined_text)
                self.assertIn("confirm", evidence.knowledge.lower())
                self.assertNotIn("GS108", evidence.knowledge)
                self.assertNotIn("V1.0", evidence.knowledge)
                self.assertNotIn("V2.0", evidence.knowledge)
        self.retriever.retrieve.assert_not_called()

    def test_only_known_disjoint_models_from_original_and_device_label_conflict(self):
        for body, labels, devices in (
            ("gs-105", ["GS105"], []),
            ("GS105 and GS108", ["GS108"], []),
            ("GS105", ["GS105", "GS108"], []),
            ("offline", ["GS108"], []),
            ("GS108", [], []),
            ("GS999", ["GS108"], []),
            ("GS108", ["GS999"], []),
            ("GS105", [], ["GS108"]),
        ):
            with self.subTest(body=body, labels=labels, devices=devices):
                observation = MultimodalObservation(model_numbers=labels, device_ids=devices)
                evidence = self.retrieve_models(
                    body, observation, translated="GS105", attachment="GS105"
                )
                self.assertEqual(evidence.product_conflicts, [])
                self.assertEqual(evidence.hit_count, 1)

    def test_attachment_text_stays_in_local_query_and_conflicts_are_reported(self):
        self.retriever.retrieve.return_value = []
        context = "X900 private report"
        observation = MultimodalObservation(switch_management_type="unmanaged")
        evidence = self.retrieve(context, observation)
        local = self.retriever.retrieve.call_args.args[0]
        self.assertIn(context, local.combined_text)
        self.assertIn("x900", local.identifiers)
        self.assertIn("离线", evidence.web_query.combined_text)
        self.assertNotIn(context, evidence.web_query.combined_text)
        self.assertNotIn("x900", evidence.web_query.identifiers)
        self.assertIn("product_conflict", evidence.product_conflicts)

    def test_private_media_fields_and_attachment_metadata_stay_local(self):
        self.retriever.retrieve.return_value = []
        observation = MultimodalObservation(
            summary="Private site DeltaHospital",
            label_text=["PrivateLabel"],
            visible_text=["PrivateOCR"],
            device_ids=["SN-CUSTOMER-1234"],
            product_identifiers=["ID-7788"],
            model_numbers=["E-GPS208"],
        )
        evidence = self.service.retrieve(
            ParsedEmail("m1", "Offline GS105", "user@example.test", "", "No link", "", ""),
            "网络连接",
            {"subject": "GS105 离线", "body": "联系李华，设备断网", "keywords": ["PrivateKeyword"]},
            observation,
            [SimpleNamespace(filename="supplier_contract_GS108.docx")],
            "X900 private report",
        )
        local = self.retriever.retrieve.call_args.args[0]
        self.assertIn("SN-CUSTOMER-1234", local.keywords)
        self.assertIn("supplier_contract_GS108", local.keywords)
        self.assertIn("X900 private report", local.combined_text)
        web = evidence.web_query
        external = (web.combined_text + " " + " ".join(web.identifiers)).casefold()
        for value in (
            "private",
            "DeltaHospital",
            "supplier",
            "GS108",
            "X900",
            "李华",
            "SN-CUSTOMER",
            "ID-7788",
        ):
            with self.subTest(value=value):
                self.assertNotIn(value.casefold(), external)
        self.assertIn("gs105", external)
        self.assertIn("e-gps208", external)

    def test_translation_risk_cannot_be_lost_during_query_filtering(self):
        self.retriever.retrieve.return_value = []
        evidence = self.service.retrieve(
            ParsedEmail("m2", "GS105 offline", "user@example.test", "", "No link", "", ""),
            "网络连接",
            {"subject": "离线", "body": "请恢复出厂设置", "keywords": []},
            None,
            [],
            "",
        )
        self.assertFalse(evidence.web_query.combined_text)
        self.assertFalse(evidence.web_query.identifiers)
