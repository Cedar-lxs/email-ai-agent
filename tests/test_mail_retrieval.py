"""验证提取出的本地检索资料和外部查询之间的边界。"""

import sys
import unittest
from pathlib import Path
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

    def test_attachment_text_stays_in_local_query_and_conflicts_are_reported(self):
        context = "X900 private report"
        observation = MultimodalObservation(switch_management_type="unmanaged")
        evidence = self.retrieve(context, observation)
        local = self.retriever.retrieve.call_args.args[0]
        self.assertIn(context, local.combined_text)
        self.assertIn("x900", local.identifiers)
        self.assertNotIn(context, evidence.web_query.combined_text)
        self.assertNotIn("x900", evidence.web_query.identifiers)
        self.assertIn("product_conflict", evidence.product_conflicts)
