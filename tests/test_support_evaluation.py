import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from email_agent.application.support_evaluation import evaluate_support_cases
from email_agent.domain.models import KnowledgeHit

TOPIC, ANSWER, OTHER = ("a" * 32, "b" * 32, "c" * 32)
POSITIVE = {
    "id": "S01",
    "zh": "如何查看端口灯？",
    "en": "How can I check the port LED?",
    "answerable": True,
    "topic_ids": [TOPIC],
    "evidence_ids": [ANSWER],
}
NEGATIVE = {
    "id": "N01",
    "zh": "运费是多少？",
    "en": "What is the shipping cost?",
    "answerable": False,
    "topic_ids": [],
    "evidence_ids": [],
}


class FixtureRetriever:
    def __init__(self, results):
        self.entries = [{"chunk_id": key} for key in (TOPIC, ANSWER, OTHER)]
        self.results = iter(results)
        self.calls = []

    def retrieve(self, query, top_k):
        self.calls.append((query.text, top_k))
        ids, degraded = next(self.results)
        self.last_trace = {
            "mode": "bm25" if degraded else "hybrid",
            "degraded_reason": "private error" if degraded else "",
        }
        # 同一文档的其他章节不能算正确。报告不应携带样例、来源、原文或错误详情。
        return [KnowledgeHit("secret body", "file", "section", 0.9, {"chunk_id": i}) for i in ids]


class SupportEvaluationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "cases.jsonl"

    def write(self, *pairs):
        self.path.write_text("\n".join(json.dumps(p) for p in pairs), encoding="utf-8")

    def test_topic_answer_negative_and_degradation_are_measured_separately(self):
        self.write(POSITIVE, NEGATIVE)
        retriever = FixtureRetriever(
            [([TOPIC], False), ([OTHER, OTHER, ANSWER], True), ([], False), ([OTHER], False)]
        )
        result = evaluate_support_cases(retriever, self.path)
        self.assertEqual(len(retriever.calls), 4)
        self.assertTrue(all(limit == 3 for _, limit in retriever.calls))
        self.assertEqual(result["cases"], 4)
        self.assertEqual(result["answerable"], 2)
        self.assertEqual(result["negative"], 2)
        self.assertEqual(result["hit_at_1"], 0.5)
        self.assertEqual(result["hit_at_3"], 1)
        self.assertEqual(result["evidence_hit_at_3"], 0.5)
        self.assertEqual(result["false_positive_rate"], 0.5)
        self.assertEqual(result["by_language"]["zh"]["false_positive_rate"], 0)
        self.assertEqual(result["by_language"]["en"]["evidence_hit_at_3"], 1)
        self.assertEqual(result["degraded"], 1)
        self.assertEqual(result["degraded_ids"], ["S01-en"])
        self.assertEqual(result["failed_ids"], ["S01-zh", "N01-en"])
        for sensitive in ("private error", "secret body", POSITIVE["en"], ANSWER):
            self.assertNotIn(sensitive, json.dumps(result))

    def test_stale_targets_are_not_evaluated_or_counted_as_hits(self):
        self.write(POSITIVE, NEGATIVE)
        retriever = FixtureRetriever([([], False), ([], False)])
        retriever.entries = [{"chunk_id": ANSWER}]
        result = evaluate_support_cases(retriever, self.path)
        self.assertEqual(result["stale_ids"], ["S01-zh", "S01-en"])
        self.assertEqual(result["evaluated"], 2)
        self.assertEqual(result["negative"], 2)
        self.assertIsNone(result["hit_at_1"])
        self.assertEqual(result["failed_ids"], [])
        self.assertEqual(len(retriever.calls), 2)

    def test_fourth_place_does_not_count(self):
        self.write(POSITIVE)
        retriever = FixtureRetriever([([OTHER, OTHER, OTHER, ANSWER], False), ([], False)])
        result = evaluate_support_cases(retriever, self.path)
        self.assertEqual(result["hit_at_3"], 0)
        self.assertEqual(result["failed_ids"], ["S01-zh", "S01-en"])
        self.assertIsNone(result["false_positive_rate"])

    def test_validate_entire_file_before_querying(self):
        for pairs in [
            (),
            (POSITIVE, POSITIVE),
            (dict(POSITIVE, evidence_ids=[]),),
            (dict(NEGATIVE, topic_ids=[TOPIC]),),
            (dict(POSITIVE, evidence_ids=["invalid"]),),
            (dict(POSITIVE, zh=""),),
            (dict(POSITIVE, id="private text"),),
        ]:
            with self.subTest(count=len(pairs)):
                self.write(*pairs)
                with self.assertRaises(ValueError):
                    evaluate_support_cases(FixtureRetriever([]), self.path)

    def test_curated_pairs_are_complete_and_independent_of_private_knowledge_files(self):
        fixture = ROOT / "evaluation" / "support_cases.jsonl"
        pairs = [json.loads(line) for line in fixture.read_text(encoding="utf-8").splitlines()]
        all_ids = {key for row in pairs for key in row["topic_ids"] + row["evidence_ids"]}
        retriever = FixtureRetriever([([], False)] * (2 * len(pairs)))
        retriever.entries = [{"chunk_id": key} for key in all_ids]
        result = evaluate_support_cases(retriever, fixture)
        self.assertGreaterEqual(result["answerable"], 20)
        self.assertGreaterEqual(result["negative"], 4)
        self.assertEqual(result["evaluated"], result["cases"])
        self.assertEqual(len(set(retriever.calls)), result["cases"])
