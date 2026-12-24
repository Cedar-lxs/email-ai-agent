"""使用模拟的候选、向量和编码器验证重排，不接触真实知识或模型。"""

import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from docs.examples import bge_m3_check
from scripts.compare_reranker import compare_cases, run_comparison

from email_agent.domain.models import RetrievalQuery
from email_agent.infrastructure.knowledge.embeddings import OpenAICompatibleEmbeddingClient
from email_agent.infrastructure.knowledge.hybrid import HybridKnowledgeRetriever
from email_agent.infrastructure.knowledge.loaders import KnowledgeBase
from email_agent.infrastructure.knowledge.reranker import Reranker
from email_agent.infrastructure.knowledge.vector_index import SQLiteVectorIndex


def candidate(score, heading, source="kb.md", content="模拟正文"):
    """构建融合后的候选，使用章节名作为便于断言的片段标识。"""
    item = {"section": heading, "source": source, "content": content, "chunk_id": heading}
    return score, item, {}


class RerankerTests(unittest.TestCase):
    """验证阈值、型号过滤、降级行为与原始评分的独立性。"""

    def test_local_promotes_evidence_without_replacing_unique_topics_or_limits(self):
        """保留诊断条件、其他主题及限制条件，将同主题解决方案前移到症状描述之前。"""
        rows = [
            candidate(0.93, "A > 故障判断条件"),
            candidate(0.88, "B > 客户常见英文表达"),
            candidate(0.86, "B > 检索关键词"),
            candidate(0.82, "A > 转人工条件"),
            candidate(0.78, "B > 通用解决方案", "different.md"),
            candidate(0.72, "B > 通用解决方案"),
            candidate(0.53, "A > 通用解决方案"),
        ]
        rank = Reranker({"enabled": True, "provider": "local"})
        result, trace = rank.rerank("设备故障", rows, 0.65)
        self.assertEqual(trace["status"], "applied")
        self.assertEqual(trace["provider"], "local")
        self.assertEqual([r[0] for r in result], [0.93, 0.72, 0.88, 0.82, 0.78, 0.86, 0.53])
        self.assertIn("rerank_score", result[2][2])
        self.assertTrue(all(not row[2] for row in rows))
        self.assertFalse(result[-1][2])

    def test_local_prefers_query_coverage_and_honors_window(self):
        """仅在窗口内从同一主题的合格证据中优先选择与查询关联更强的片段。"""
        rows = [
            candidate(0.93, "A > 问题标题"),
            candidate(0.92, "A > 检索关键词"),
            candidate(0.79, "A > 通用解决方案", content="检查电源"),
            candidate(0.78, "A > 已确认的可能原因", content="检查端口阻塞"),
        ]
        for window, expected in [(2, 0.93), (3, 0.79), (4, 0.78)]:
            rank = Reranker({"enabled": True, "provider": "local", "top_n": window})
            result, _ = rank.rerank("端口阻塞", rows, 0.65)
            self.assertEqual(result[0][0], expected)

    def test_first_result_can_only_move_within_the_same_product_and_topic(self):
        """中英文症状可被同产品证据替代，其他型号或不同文章的高覆盖率结果不前移。"""
        rank = Reranker({"enabled": True, "provider": "local"})
        for question, heading in (
            ("端口协商失败", "客户常见中文表达"),
            ("Link negotiation failed", "客户常见英文表达"),
        ):
            rows = [
                candidate(0.94, f"A > {heading}", content=question),
                candidate(0.93, "B > 通用解决方案", content=question),
                candidate(0.89, "A > 通用解决方案", content=question),
                candidate(0.86, "A > 已确认的可能原因（片段 1）"),
            ]
            for row, model in zip(rows, ["x10", "x10", "x12", "x10"], strict=True):
                row[2]["identifier_matches"] = [model]
            ordered, _ = rank.rerank(question, rows, 0.65)
            self.assertEqual([r[0] for r in ordered], [0.86, 0.93, 0.89, 0.94])

    def test_cross_encoder_reads_generator_in_input_order_only_for_eligible_rows(self):
        """兼容 FastEmbed 按输入顺序逐条返回的浮点数，保留置信度与同分次序。"""
        rows = [candidate(0.9, "A"), candidate(0.8, "B"), candidate(0.7, "C"), candidate(0.5, "D")]
        model = Mock()
        model.rerank.return_value = iter([-1.2, 1.5, 1.5])
        with patch.object(Reranker, "_load_model", return_value=model):
            rank = Reranker({"enabled": True, "provider": "cross_encoder"})
            result, trace = rank.rerank("端口", rows, 0.65)
        self.assertEqual([r[0] for r in result], [0.8, 0.7, 0.9, 0.5])
        self.assertEqual(len(model.rerank.call_args.args[1]), 3)
        self.assertEqual(trace["status"], "applied")

    def test_bad_scores_roll_back_whole_batch_and_hide_exception_text(self):
        """异常、缺项、重复下标和非法分值都不允许污染基线结果或追踪信息。"""
        rows = [candidate(0.9, "A"), candidate(0.8, "B")]
        for values in (
            [0.8],
            [0.4, float("nan")],
            [{"index": 0, "score": 1}] * 2,
            RuntimeError("PRIVATE"),
        ):
            model = Mock()
            if isinstance(values, Exception):
                model.rerank.side_effect = values
            else:
                model.rerank.return_value = iter(values)
            with patch.object(Reranker, "_load_model", return_value=model):
                rank = Reranker({"enabled": True, "provider": "cross_encoder"})
                result, trace = rank.rerank("端口", rows, 0.65)
            self.assertEqual(result, rows)
            self.assertEqual(trace["status"], "degraded")
            self.assertNotIn("PRIVATE", json.dumps(trace))
            self.assertTrue(all(not row[2] for row in rows))

    def test_unconfigured_model_never_downloads_or_silently_switches_providers(self):
        """缺少本地模型时显式降级，关闭重排时直接使用原始结果。"""
        rows = [candidate(0.9, "A"), candidate(0.8, "B")]
        with patch.dict(sys.modules, {"fastembed.rerank.cross_encoder": Mock()}) as modules:
            for enabled, expected in [(False, "disabled"), (True, "degraded")]:
                rank = Reranker({"enabled": enabled, "provider": "cross_encoder"})
                result, trace = rank.rerank("端口", rows, 0.65)
                self.assertEqual(result, rows)
                self.assertEqual(trace["status"], expected)
            modules["fastembed.rerank.cross_encoder"].TextCrossEncoder.assert_not_called()

    def test_config_errors_are_reported_without_interrupting_retrieval(self):
        """可选配置错误不应中断收件主流程，追踪需标明出错阶段。"""
        rows = [candidate(0.92, "A"), candidate(0.80, "B")]
        for config in ({"top_n": "bad"}, {"top_n": 0}, {"provider": "unknown"}):
            rank = Reranker({"enabled": True, **config})
            result, trace = rank.rerank("端口", rows, 0.65)
            self.assertEqual(result, rows)
            self.assertEqual(trace["status"], "degraded")
            self.assertEqual(trace["reason"], "重排配置无效")

    def test_explicit_model_directory_is_passed_in_offline_mode(self):
        """验证模型目录和仅本地参数传递，兼容按分值排序返回的下标记录。"""
        rows = [candidate(0.92, "A"), candidate(0.80, "B")]
        module = Mock()
        module.TextCrossEncoder.return_value.rerank.return_value = [
            {"index": 1, "score": 2.1},
            {"index": 0, "score": 0.4},
        ]
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(sys.modules, {"fastembed.rerank.cross_encoder": module}),
        ):
            rank = Reranker({"enabled": True, "model": "test", "model_path": folder})
            result, trace = rank.rerank("端口", rows, 0.65)
            self.assertEqual([row[0] for row in result], [0.80, 0.92])
            self.assertEqual(trace["provider"], "cross_encoder")
            module.TextCrossEncoder.assert_called_once_with(
                model_name="test",
                specific_model_path=str(Path(folder).resolve()),
                local_files_only=True,
            )

    def test_model_cannot_resurrect_other_products_or_rejected_candidates(self):
        """先执行型号过滤和置信度门槛，重排器只能看到通过筛选的候选。"""
        with tempfile.TemporaryDirectory() as folder:
            retriever = HybridKnowledgeRetriever(
                folder, {"min_confidence": 0.75, "reranker": {"enabled": True, "provider": "local"}}
            )
            other = candidate(0.91, "B")[1]
            other["identifiers"] = ["SW200"]
            wanted = candidate(0.88, "A")[1]
            wanted["identifiers"] = ["SW100"]
            retriever._bm25 = Mock(return_value=[(100, other), (1, wanted)])
            hits = retriever.retrieve(RetrievalQuery("故障", identifiers=("SW100",)))
            self.assertEqual([h.section for h in hits], ["A"])
            self.assertEqual(retriever.last_trace["reranker"]["status"], "skipped")
            self.assertFalse(retriever.search("故障"))
            self.assertEqual(retriever.get_stats()["reranker"]["provider"], "local")

    def test_compare_replays_identical_candidates_and_reports_new_evidence(self):
        """两种语言各召回一次，两个实验共享候选，指标不包含题目或正文。"""
        rows = [
            candidate(0.91, "A > 故障判断条件"),
            candidate(0.90, "B > 客户常见英文表达"),
            candidate(0.87, "B > 检索关键词"),
            candidate(0.72, "B > 通用解决方案"),
        ]
        ids = [c * 32 for c in "abcd"]
        for (_, item, _), chunk_id in zip(rows, ids):
            item["chunk_id"] = chunk_id
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "cases.jsonl"
            retriever = HybridKnowledgeRetriever(folder, {"min_confidence": 0.65})
            retriever.store.entries = [item for _, item, _ in rows]
            retriever.recall = Mock(return_value=("query", "hybrid", rows, ""))
            pair = {
                "id": "S01",
                "answerable": True,
                "topic_ids": ids[1:3],
                "evidence_ids": ids[3:],
                "zh": "设备问题",
                "en": "private description",
            }
            path.write_text(json.dumps(pair), encoding="utf8")
            result = compare_cases(retriever, path, {"provider": "local"})
            self.assertEqual(retriever.recall.call_count, 2)
            self.assertEqual(result["baseline"]["evidence_hit_at_3"], 0)
            self.assertEqual(result["reranked"]["evidence_hit_at_3"], 1)
            self.assertEqual(result["baseline"]["evidence_mrr_at_3"], 0)
            self.assertEqual(result["reranked"]["evidence_mrr_at_3"], 0.5)
            self.assertEqual(result["reranked"]["evidence_hit_at_1"], 0)
            self.assertEqual(result["reranked"]["by_language"]["en"]["evidence_mrr_at_3"], 0.5)
            self.assertEqual(result["improved_ids"], ["S01-en", "S01-zh"])
            self.assertEqual(result["regressed_ids"], [])
            self.assertEqual(result["changed_top_3"], 2)
            self.assertNotIn("private description", json.dumps(result))
            self.assertEqual(retriever.reranker.status, "disabled")

    def test_evidence_metrics_include_misses_and_ignore_stale_cases(self):
        """中文问题首条命中，英文问题第三条命中，失效标注不影响均值。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "cases.jsonl"
            retriever = HybridKnowledgeRetriever(folder, {})
            rows = [candidate(0.9, c * 32) for c in "abc"]
            retriever.store.entries = [item for _, item, _ in rows]
            retriever.recall = Mock(
                side_effect=[("zh", "hybrid", rows, ""), ("en", "hybrid", rows[::-1], "")]
            )
            pair = {
                "id": "S01",
                "answerable": True,
                "topic_ids": [],
                "evidence_ids": ["a" * 32],
                "zh": "排查步骤",
                "en": "checks",
            }
            stale = {**pair, "id": "S02", "evidence_ids": ["d" * 32]}
            path.write_text(json.dumps(pair) + "\n" + json.dumps(stale), encoding="utf8")
            metrics = compare_cases(retriever, path, {"provider": "local"})["baseline"]
            self.assertEqual(metrics["evidence_hit_at_1"], 0.5)
            self.assertAlmostEqual(metrics["evidence_mrr_at_3"], 2 / 3)
            self.assertAlmostEqual(metrics["by_language"]["en"]["evidence_mrr_at_3"], 1 / 3)
            path.write_text(json.dumps(stale), encoding="utf8")
            metrics = compare_cases(retriever, path, {"provider": "local"})["baseline"]
            self.assertIsNone(metrics["evidence_mrr_at_3"])
            self.assertIsNone(metrics["evidence_hit_at_1"])

    def test_script_uses_local_snapshot_without_requiring_mail_credentials(self):
        """使用临时知识和模拟向量端到端评测，确认不更新来源库、不允许外部嵌入服务。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            knowledge = root / "knowledge"
            knowledge.mkdir()
            (knowledge / "test.md").write_text(
                "# 网络\n设备连接中断，请先检查端口对应的指示灯是否亮起。\n\n"
                "# 电源\n电源故障请检查外接电源是否通电，然后记录具体的故障表现。",
                encoding="utf8",
            )
            store = KnowledgeBase(str(knowledge))
            vectors = root / "fixture.sqlite"
            client = Mock(model="test", dimensions=2)
            client.embed.return_value = [[1.0, 0.0]] * len(store.chunks)
            with SQLiteVectorIndex(vectors, client) as index_db:
                index_db.sync(store.chunks)
            original = vectors.read_bytes()
            (root / "evaluation").mkdir()
            pair = {
                "id": "S01",
                "answerable": True,
                "topic_ids": [],
                "evidence_ids": [store.chunks[0].chunk_id],
                "zh": "网络",
                "en": "network",
            }
            (root / "evaluation" / "support_cases.jsonl").write_text(
                json.dumps(pair), encoding="utf8"
            )
            config = root / "config.yaml"
            rag = {
                "mode": "hybrid",
                "index_path": vectors.name,
                "embedding": {"provider": "ollama", "model": "test", "dimensions": 2},
            }
            config.write_text(json.dumps({"rag": rag}), encoding="utf8")
            paths = Mock(root=root, runtime_root=root, config=config, knowledge=knowledge)
            with (
                patch("scripts.compare_reranker.get_project_paths", return_value=paths),
                patch.object(
                    OpenAICompatibleEmbeddingClient, "embed_query", return_value=[1.0, 0.0]
                ) as embed,
            ):
                report = run_comparison(False, "local")
                self.assertEqual(report["applied"], 2)
                self.assertEqual(report["baseline"]["degraded"], 0)
                self.assertEqual(vectors.read_bytes(), original)
                rag["embedding"]["provider"] = "openai_compatible"
                config.write_text(json.dumps({"rag": rag}), encoding="utf8")
                with self.assertRaises(ValueError):
                    run_comparison(False, "local")
                self.assertEqual(embed.call_count, 2)

    def test_bge_verification_accepts_local_rules_and_rejects_degraded_vectors(self):
        """用临时索引复现指南检查，开启规则后仍验证模型、维度和实时向量召回。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            knowledge = root / "knowledge"
            knowledge.mkdir()
            (knowledge / "fixture.md").write_text(
                "# 故障\n设备重启后端口指示灯不亮，应检查网线和端口是否正常。",
                encoding="utf8",
            )
            chunks = KnowledgeBase(str(knowledge)).chunks
            index = root / bge_m3_check.INDEX
            vector = [1.0] + [0.0] * 1023
            client = Mock(model="bge-m3", dimensions=1024)
            client.embed.return_value = [vector] * len(chunks)
            with SQLiteVectorIndex(index, client) as db:
                db.sync(chunks)
            emb = {
                "provider": "ollama",
                "model": "bge-m3",
                "api_base": bge_m3_check.URL,
                "dimensions": 1024,
            }
            rag = {
                "mode": "hybrid",
                "index_path": str(index),
                "embedding": emb,
                "reranker": {"enabled": True, "provider": "local"},
            }
            paths = Mock(runtime_root=root, knowledge=knowledge)
            with (
                patch.object(bge_m3_check, "get_project_paths", return_value=paths),
                patch.object(bge_m3_check, "load_config", return_value={"rag": rag}),
                patch.object(
                    OpenAICompatibleEmbeddingClient, "embed_query", return_value=vector
                ) as embed,
                redirect_stdout(StringIO()),
            ):
                bge_m3_check.check_index(False)
                self.assertEqual(embed.call_count, 2)
                emb["dimensions"] = 512
                with self.assertRaisesRegex(ValueError, "维度"):
                    bge_m3_check.check_index(False)
                emb["dimensions"] = 1024
                embed.side_effect = RuntimeError("unavailable")
                with self.assertRaisesRegex(ValueError, "检索未通过"):
                    bge_m3_check.check_index(False)
