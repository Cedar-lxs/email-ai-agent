import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.infrastructure.knowledge.embeddings import OpenAICompatibleEmbeddingClient

MODULE = "email_agent.infrastructure.knowledge.embeddings"


def response(*vectors, status=200):
    result = Mock(status_code=status)
    result.json.return_value = {
        "data": [{"index": i, "embedding": vector} for i, vector in enumerate(vectors)]
    }
    return result


class EmbeddingRecoveryTests(unittest.TestCase):
    def setUp(self):
        patcher = patch(f"{MODULE}.httpx.post")
        self.post = patcher.start()
        self.addCleanup(patcher.stop)
        self.client = OpenAICompatibleEmbeddingClient(
            "private-key",
            "http://127.0.0.1:11434/v1",
            "bge-m3",
            dimensions=2,
            timeout=120,
            retries=1,
            trust_env=False,
        )

    @patch(f"{MODULE}.time.monotonic")
    def test_auth_failure_cools_down_then_next_query_recovers(self, clock):
        clock.return_value = 100.0
        self.post.side_effect = [response(status=403), response([0.2, 0.9])]
        with self.assertRaisesRegex(RuntimeError, "鉴权失败"):
            self.client.embed_query("question")
        self.assertEqual(self.client.retry_after_seconds, 300)
        clock.return_value = 399.5
        self.assertFalse(self.client.available)
        with self.assertRaisesRegex(RuntimeError, "403"):
            self.client.embed_query("blocked")
        self.assertEqual(self.post.call_count, 1)
        clock.return_value = 400.0
        self.assertTrue(self.client.available)
        self.assertEqual(self.client.embed_query("resumed"), [0.2, 0.9])
        self.assertEqual(self.client.disabled_reason, "")
        self.assertEqual(self.client.retry_after_seconds, 0)
        self.assertEqual(self.post.call_count, 2)

    @patch(f"{MODULE}.time.monotonic")
    def test_transient_failure_and_failed_recovery_restart_short_cooldown(self, clock):
        clock.return_value = 10.0
        self.post.side_effect = [
            response(status=503),
            httpx.ReadTimeout("private-key"),
            response([1.0, 0.0]),
        ]
        with self.assertRaisesRegex(RuntimeError, "503"):
            self.client.embed_query("sample")
        self.assertFalse(self.client.available)
        self.assertEqual(self.client.retry_after_seconds, 30)
        clock.return_value = 40.0
        with self.assertRaisesRegex(RuntimeError, "超时"):
            self.client.embed_query("sample")
        self.assertFalse(self.client.available)
        self.assertNotIn("private-key", self.client.disabled_reason)
        clock.return_value = 70.0
        self.assertEqual(self.client.embed_query("sample"), [1.0, 0.0])

    def test_manual_probe_uses_one_short_request_and_recovers_during_cooldown(self):
        self.client.retries = 3
        self.post.side_effect = [
            httpx.ConnectError("private-key http://127.0.0.1:11434/v1 customer body"),
            response([0.1, 0.3]),
        ]
        failed = self.client.health_check()
        self.assertFalse(failed["ok"])
        self.assertFalse(self.client.available)
        self.assertGreater(failed["retry_after_seconds"], 0)
        for private in ("private-key", "127.0.0.1", "customer body"):
            self.assertNotIn(private, str(failed))
        self.assertEqual(self.post.call_count, 1)

        restored = self.client.health_check()
        self.assertTrue(restored["ok"])
        self.assertTrue(self.client.available)
        self.assertEqual(restored["dimensions"], 2)
        self.assertEqual(restored["retry_after_seconds"], 0)
        self.assertIsInstance(restored["latency_ms"], int)
        self.assertEqual(self.post.call_count, 2)
        req = self.post.call_args.kwargs
        self.assertFalse(req["trust_env"])
        self.assertLessEqual(req["timeout"], 12)
        self.assertEqual(req["json"]["input"], ["Embedding health check"])

    def test_unconfigured_never_makes_a_request(self):
        self.client.api_key = ""
        result = self.client.health_check()
        self.assertFalse(result["ok"])
        self.assertIn("未配置", result["message"])
        self.assertEqual(result["retry_after_seconds"], 0)
        self.post.assert_not_called()

    def test_invalid_vectors_and_duplicate_indices_are_not_accepted(self):
        for bad in (
            [0.0, -0.0],
            [True, 1],
            [1, None],
            [1],
            [1, float("nan")],
            [1, float("inf")],
            [1e100, 0.0],
        ):
            with self.subTest(vector=bad):
                self.post.return_value = response(bad)
                self.assertFalse(self.client.health_check()["ok"])
        self.post.return_value = response([1, 0])
        self.assertTrue(self.client.health_check()["ok"])
        result = response([1, 0], [0, 1])
        result.json.return_value["data"][1]["index"] = 0
        self.post.return_value = result
        with self.assertRaisesRegex(RuntimeError, "序号"):
            self.client.embed(["first", "second"])

    def test_transport_runtime_errors_and_malformed_json_never_expose_private_details(self):
        malformed = response()
        malformed.json.side_effect = ValueError("private-key")
        self.post.side_effect = [RuntimeError("private-key"), malformed]
        for _ in range(2):
            result = self.client.health_check()
            self.assertFalse(result["ok"])
            self.assertNotIn("private-key", str(result))
            self.assertNotIn("private-key", self.client.disabled_reason)

    def test_late_timeout_cannot_block_client_after_successful_check(self):
        started, release = Event(), Event()

        def timeout_after_probe(*args, **kwargs):
            if kwargs["json"]["input"] == ["late"]:
                started.set()
                self.assertTrue(release.wait(3))
                raise httpx.ReadTimeout("timeout")
            return response([1, 0])

        self.post.side_effect = timeout_after_probe
        with ThreadPoolExecutor(max_workers=1) as pool:
            old = pool.submit(self.client.embed_query, "late")
            try:
                self.assertTrue(started.wait(2))
                self.assertTrue(self.client.health_check()["ok"])
            finally:
                release.set()
            with self.assertRaisesRegex(RuntimeError, "超时"):
                old.result()
        self.assertTrue(self.client.available)

    def test_normal_request_retries_transient_failure_and_preserves_order(self):
        result = response([1, 0], [0, 1])
        result.json.return_value["data"].reverse()
        self.client.retries = 2
        self.post.side_effect = [response(status=503), result]
        with patch(f"{MODULE}.time.sleep") as sleep:
            self.assertEqual(self.client.embed(["a", "b"]), [[1, 0], [0, 1]])
        sleep.assert_called_once()
        self.assertTrue(self.client.available)

    def test_concurrent_manual_checks_share_one_recovery_attempt(self):
        self.post.return_value = response(status=401)
        with self.assertRaises(RuntimeError):
            self.client.embed_query("failure")
        started, release = Event(), Event()

        def slow_response(*args, **kwargs):
            started.set()
            self.assertTrue(release.wait(3))
            return response([1, 0])

        self.post.side_effect = slow_response
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.client.health_check)
            try:
                self.assertTrue(started.wait(2))
                self.assertFalse(self.client.available)
                duplicate = self.client.health_check()
                self.assertFalse(duplicate["ok"])
                self.assertIn("进行中", duplicate["message"])
                self.assertEqual(self.post.call_count, 2)
            finally:
                release.set()
            self.assertTrue(first.result()["ok"])
        self.assertTrue(self.client.available)
