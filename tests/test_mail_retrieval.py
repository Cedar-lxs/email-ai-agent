"""验证提取出的本地检索资料和外部查询之间的边界。"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.mail_retrieval import MailRetrieval
from email_agent.domain.models import KnowledgeHit, MultimodalObservation, ParsedEmail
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

    def test_threshold_applies_to_evidence_and_fallback_trace(self):
        evidence = self.retrieve()
        self.assertEqual(self.retriever.retrieve.call_args.args[1], 4)
        self.assertEqual(evidence.hit_count, 1)
        self.assertIn("符合阈值", evidence.knowledge)
        self.assertNotIn("低于阈值", evidence.knowledge)
        self.assertEqual([hit["section"] for hit in evidence.trace["hits"]], ["A"])
        self.assertFalse(evidence.web_query.combined_text)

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
