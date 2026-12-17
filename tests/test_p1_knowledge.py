"""只用合成产品资料、临时向量库和假搜索响应检查售后证据。"""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.email_service import EmailAgent
from email_agent.application.knowledge_service import KnowledgeService
from email_agent.domain.models import ParsedEmail, RetrievalQuery
from email_agent.infrastructure.knowledge.hybrid import HybridKnowledgeRetriever
from email_agent.infrastructure.knowledge.lexical import LexicalKnowledgeRetriever
from email_agent.infrastructure.knowledge.vector_index import SQLiteVectorIndex
from email_agent.infrastructure.product_index import ProductIndex


class EmbeddingStub:
    available = True
    model = "local-test"
    failed = False

    def embed(self, texts):
        if self.failed:
            raise RuntimeError("temporarily unavailable")
        return [[1.0, 0.0] for _ in texts]

    def embed_query(self, text):
        return [1.0, 0.0]


class KnowledgeRevisionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.kb = self.root / "docs"
        self.kb.mkdir()
        self.source = self.kb / "GPS208.md"
        self.write_spec("120W")
        self.emb = EmbeddingStub()
        self.index = SQLiteVectorIndex(self.root / "vectors.db", self.emb)
        self.addCleanup(self.index.close)
        self.question = RetrievalQuery("GPS208 PoE", identifiers=("gps208",))

    def write_spec(self, power):
        self.source.write_text(
            f"# GPS208 PoE guide\nPoE: {power}\nGPS208 power budget is {power}.", encoding="utf-8"
        )

    def hybrid(self):
        return HybridKnowledgeRetriever(self.kb, {"min_confidence": 0.65}, self.emb, self.index)

    def worker(self, retriever):
        agent = EmailAgent.__new__(EmailAgent)
        agent.kb = agent.retriever = retriever
        agent.top_k = 3
        agent.config = {"rag": {"min_confidence": 0.65}}
        agent.product_index = ProductIndex.from_knowledge(self.kb)
        agent.logger = Mock()
        agent.db = Mock()
        return agent

    def evidence(self, worker):
        return worker._retrieve_evidence(
            ParsedEmail("msg", "GPS208 PoE", "user@example.org", "", "Power?", "", ""),
            SimpleNamespace(intent="技术参数咨询"),
            {"subject": "GPS208", "body": "PoE 功率", "keywords": ["GPS208"]},
            None,
            [],
            "",
        )

    def test_failed_rebuild_never_merges_old_and_new_power_ratings(self):
        retriever = self.hybrid()
        retriever.rebuild()
        self.write_spec("60W")
        self.emb.failed = True
        retriever.rebuild()
        self.assertEqual(retriever.last_rebuild["status"], "degraded")
        self.assertEqual(self.index.count(), 1)
        self.emb.failed = False
        for current in (retriever, self.hybrid()):
            with self.subTest(restarted=current is not retriever):
                hits = current.retrieve(self.question)
                self.assertEqual(len(hits), 1)
                self.assertIn("60W", hits[0].content)
                self.assertNotIn("120W", hits[0].content)
        retriever.rebuild()
        self.assertIn("vector_score", retriever.retrieve(self.question)[0].metadata)

    def test_deletion_survives_vector_outage_and_worker_restart(self):
        manager = self.hybrid()
        manager.rebuild()
        self.emb.failed = True
        KnowledgeService(self.kb, manager).delete([self.source.name])
        self.emb.failed = False
        self.emb.embed_query = Mock(return_value=[1.0, 0.0])
        self.assertEqual(self.hybrid().retrieve(self.question), [])
        self.emb.embed_query.assert_not_called()

    def test_deleted_knowledge_disappears_in_existing_workers_including_product_facts(self):
        workers = [self.worker(self.hybrid()), self.worker(LexicalKnowledgeRetriever(self.kb))]
        for worker in workers:
            self.assertIn("120W", self.evidence(worker).product_context)
        KnowledgeService(self.kb, self.hybrid()).delete([self.source.name])
        for worker in workers:
            with self.subTest(retriever=type(worker.retriever).__name__):
                evidence = self.evidence(worker)
                self.assertEqual(evidence.knowledge, "")
                self.assertEqual(evidence.product_context, "")
                self.assertFalse(evidence.hit_count)

    def test_changed_knowledge_reloads_product_index_even_in_same_process(self):
        worker = self.worker(self.hybrid())
        self.assertIn("120W", self.evidence(worker).knowledge)
        self.write_spec("60W")
        KnowledgeService(self.kb, worker.retriever).rebuild()
        evidence = self.evidence(worker)
        self.assertNotIn("120W", evidence.knowledge)
        self.assertIn("60W", evidence.product_context)

    def test_rebuild_degradation_is_not_reported_as_a_complete_success(self):
        manager = self.hybrid()
        manager.rebuild()
        self.write_spec("60W")
        self.emb.failed = True
        reporter = Mock()
        service = KnowledgeService(self.kb, manager, health_reporter=reporter)
        service.rebuild()
        reporter.failure.assert_called_once()
        reporter.success.assert_not_called()
        # 客户端在鉴权失败后会暂停请求，跳过向量步骤不能当作故障已经恢复。
        self.emb.available = False
        self.emb.disabled_reason = "access denied"
        service.rebuild()
        reporter.success.assert_not_called()
        self.emb.available = True
        self.emb.disabled_reason = ""
        self.emb.failed = False
        service.rebuild()
        reporter.success.assert_called_once_with("knowledge", "rebuild")


class ExternalReferenceTests(unittest.TestCase):
    def setUp(self):
        self.agent = EmailAgent.__new__(EmailAgent)
        self.agent.logger = Mock()
        self.agent.web_search = SimpleNamespace(search=Mock())
        self.agent.web_search_config = {"auto_send_low_risk": True}

    @staticmethod
    def ref(title, text):
        return SimpleNamespace(title=title, snippet=text, url="https://example.org/doc")

    def test_default_configuration_requires_approval_for_web_sources(self):
        config = Path(__file__).resolve().parents[1] / "config.yaml"
        setting = next(
            line
            for line in config.read_text(encoding="utf-8-sig").splitlines()
            if line.strip().startswith("auto_send_low_risk:")
        )
        self.assertEqual(setting.partition("#")[0].strip(), "auto_send_low_risk: false")

    def test_irrelevant_or_conflicting_results_do_not_supply_evidence(self):
        for page in (
            self.ref("Clouds", "Weekly weather forecast."),
            self.ref("GPS210", "GPS210 PoE switch budget 120W."),
            self.ref("Guide", "Switch VLAN configuration."),
        ):
            with self.subTest(title=page.title):
                self.agent.web_search.search.return_value = [page]
                context, trace = self.agent._search_web_context(RetrievalQuery("GPS208 PoE budget"))
                self.assertEqual(context, "")
                self.assertFalse(trace["hits"])

    def test_only_relevant_results_appear_in_context_and_audit(self):
        self.agent.web_search.search.return_value = [
            self.ref("Irrelevant", "Weather report"),
            self.ref("Port troubleshooting", "Check Ethernet cable and link status."),
        ]
        context, trace = self.agent._search_web_context(RetrievalQuery("GS105 offline"))
        self.assertNotIn("Weather", context)
        self.assertIn("Ethernet", context)
        self.assertEqual(len(trace["hits"]), 1)
        self.assertGreater(trace["hits"][0]["score"], 0)
