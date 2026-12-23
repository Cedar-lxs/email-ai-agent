import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.knowledge.hybrid import HybridKnowledgeRetriever
from email_agent.infrastructure.knowledge.vector_index import SQLiteVectorIndex
from email_agent.web.app import create_app


class EmbeddingHealthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        self.client = SimpleNamespace(
            model="runtime", dimensions=2, available=True, disabled_reason="",
            api_key="private-key", embed=lambda texts: [[1, 0] for _ in texts],
            embed_query=lambda text: [1, 0],
            health_check=Mock(return_value={
                "ok": True, "message": "连接正常", "latency_ms": 12,
                "dimensions": 2, "unsafe": "private-key",
            }),
        )
        index = SQLiteVectorIndex(folder / "test.sqlite", self.client)
        self.addCleanup(index.close)
        (folder / "faq.txt").write_text("A switch port can remain down after reboot.", encoding="utf8")
        self.r = HybridKnowledgeRetriever(folder, {"reranker": {"enabled": False}}, self.client, index)
        self.r.rebuild()
        self.assertEqual(index.count(), 1)
        db = EmailDB(str(folder / "mail.db"))
        self.addCleanup(db.conn.close)
        self.agent = SimpleNamespace(
            db=db, retriever=self.r,
            config={"rag": {"mode": "hybrid", "embedding": {"model": "old-config"}}},
        )
        self.app = create_app(self.agent, object(), object(), True)
        self.web = self.app.test_client()
        setup = self.web.post("/api/auth/setup", json={
            "username": "admin", "password": "SecureAdmin!2026", "confirm_password": "SecureAdmin!2026"
        })
        self.headers = {"X-CSRF-Token": setup.get_json()["csrf_token"]}
        self.route = "/api/settings/test-embedding"

    def test_status_uses_live_model_and_does_not_send_probe(self):
        rag = self.web.get("/api/settings").get_json()["rag"]
        self.assertEqual(rag["embedding_model"], "runtime")
        self.assertEqual(rag["embedding_health"]["vectors"], 1)
        self.assertEqual(rag["embedding_health"]["status"], "unchecked")
        self.client.health_check.assert_not_called()

    def test_only_authorized_probe_returns_safe_fields(self):
        self.assertEqual(self.app.test_client().post(self.route).status_code, 401)
        self.assertEqual(self.web.post(self.route).status_code, 403)
        self.client.health_check.assert_not_called()
        data = self.web.post(self.route, headers=self.headers).get_json()
        self.assertTrue(data["ok"])
        self.assertEqual((data["vectors"], data["chunks"], data["latency_ms"]), (1, 1, 12))
        self.assertNotIn("private-key", str(data))
        self.client.health_check.assert_called_once_with()

    def test_bad_index_cannot_appear_healthy_even_when_row_count_matches(self):
        for assignment in ("content_hash='old'", "model='old'", "dimensions=3", "vector=X'01'"):
            with self.subTest(assignment=assignment):
                self.r.vector_index.conn.execute("UPDATE vectors SET " + assignment)
                data = self.web.post(self.route, headers=self.headers).get_json()
                self.assertFalse(data["ok"])
                self.assertEqual(data["vectors"], 0)
                self.assertEqual(data["status"], "index_incomplete")
                self.r.vector_index.conn.rollback()

    def test_probe_does_not_leak_unexpected_exceptions(self):
        self.client.health_check.side_effect = RuntimeError("sensitive-text")
        result = self.web.post(self.route, headers=self.headers)
        self.assertEqual(result.status_code, 200)
        self.assertFalse(result.get_json()["ok"])
        self.assertNotIn("sensitive-text", result.get_data(as_text=True))

    def test_degradation_records_empty_index_or_cooldown(self):
        self.r.vector_index.conn.execute("DELETE FROM vectors")
        self.r.search("switch port")
        self.assertEqual(self.r.last_trace["mode"], "bm25")
        self.assertIn("索引", self.r.last_trace["degraded_reason"])
        self.client.available = False
        self.client.disabled_reason = "请求超时"
        self.r.search("switch port")
        self.assertIn("超时", self.r.last_trace["degraded_reason"])
        self.assertNotIn("未配置", self.r.last_trace["degraded_reason"])

    def test_keyword_mode_has_no_embedding_probe(self):
        self.agent.retriever = SimpleNamespace()
        result = self.web.post(self.route, headers=self.headers).get_json()
        self.assertEqual(result["status"], "disabled")
        self.client.health_check.assert_not_called()

    def test_rebuild_replaces_dimension_or_blob_mismatch(self):
        self.r.vector_index.conn.execute("UPDATE vectors SET dimensions=1, vector=X'01'")
        self.r.rebuild()
        self.assertEqual(self.r.last_rebuild["embedded"], 1)
        self.assertEqual(self.r.vector_index.matching_count(self.r.store.chunks), 1)

    def test_settings_provides_manual_check_and_feedback(self):
        frontend = Path(__file__).resolve().parents[1] / "frontend/src"
        page = (frontend / "views/Settings.vue").read_text(encoding="utf8")
        api = (frontend / "api/settings.js").read_text(encoding="utf8")
        self.assertIn("settingsApi.testEmbedding()", page)
        self.assertIn("embedding_health", page)
        self.assertIn("/settings/test-embedding", api)

    def test_probe_failure_explains_when_to_retry(self):
        self.client.health_check.return_value = {
            "ok": False, "message": "向量服务请求超时", "latency_ms": 12000,
            "retry_after_seconds": 30,
        }
        data = self.web.post(self.route, headers=self.headers).get_json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["retry_after_seconds"], 30)
        self.assertEqual(data["status"], "degraded")
