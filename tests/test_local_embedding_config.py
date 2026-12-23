import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.infrastructure.knowledge.factory import create_retriever


class LocalEmbeddingConfigTests(unittest.TestCase):
    def build_client(self, provider, base="http://127.0.0.1:11434/v1"):
        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ,
            EMBEDDING_MODEL="old-cloud-model",
            EMBEDDING_BASE_URL="https://example.test/v1",
            EMBEDDING_API_KEY="old-cloud-key",
        ):
            rag = {
                "mode": "hybrid",
                "embedding": {"provider": provider, "model": "bge-m3", "api_base": base},
                "index_path": str(Path(folder) / "index.sqlite"),
            }
            retriever = create_retriever({"rag": rag}, Path(folder) / "knowledge")
            with retriever.vector_index:
                return retriever.embedding_client

    def test_local_config_ignores_inherited_cloud_profile(self):
        client = self.build_client("ollama")
        self.assertEqual(client.model, "bge-m3")
        self.assertEqual(client.base_url, "http://127.0.0.1:11434/v1")
        self.assertEqual(client.api_key, "ollama")
        self.assertTrue(client.available)

    def test_existing_compatible_provider_honors_environment(self):
        client = self.build_client("openai_compatible")
        self.assertEqual(client.model, "old-cloud-model")
        self.assertEqual(client.base_url, "https://example.test/v1")
        self.assertEqual(client.api_key, "old-cloud-key")

    def test_local_mode_rejects_nonlocal_endpoints(self):
        for url in ["https://example.test/v1", "http://127.0.0.1@example.test/v1"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.build_client("ollama", url)
