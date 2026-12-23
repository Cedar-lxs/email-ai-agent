"""知识检索器工厂。"""

import os
from urllib.parse import urlsplit

from email_agent.infrastructure.knowledge.embeddings import OpenAICompatibleEmbeddingClient
from email_agent.infrastructure.knowledge.hybrid import HybridKnowledgeRetriever
from email_agent.infrastructure.knowledge.lexical import LexicalKnowledgeRetriever
from email_agent.infrastructure.knowledge.vector_index import SQLiteVectorIndex
from email_agent.paths import get_project_paths, resolve_from_root


def create_retriever(config: dict, knowledge_dir):
    """按 RAG 配置创建关键词或混合检索器，本地 Ollama 模式只接受本机地址。"""
    rag = config.get("rag", {})
    mode = rag.get("mode", "lexical")
    if mode == "lexical":
        return LexicalKnowledgeRetriever(
            knowledge_dir,
            chunk_size=int(rag.get("chunk_size", 900)),
            chunk_overlap=int(rag.get("chunk_overlap", 120)),
        )
    if mode not in {"vector", "hybrid"}:
        raise ValueError(f"不支持的检索模式: {mode}")
    # vector 与 hybrid 共用检索器，向量服务不可用时仍可通过本地 BM25 查询。
    embedding = rag.get("embedding", {})
    local = embedding.get("provider") == "ollama"
    if local:
        # 本机模型与向量库必须配套，不能混入启动器继承的云端模型名、地址或密钥。
        base_url = embedding.get("api_base", "http://127.0.0.1:11434/v1")
        address = urlsplit(base_url)
        if (
            address.scheme not in {"http", "https"}
            or address.hostname not in {"127.0.0.1", "localhost", "::1"}
            or address.username is not None
            or address.query
            or address.fragment
        ):
            raise ValueError("本地 Ollama 仅支持本机地址，请检查 rag.embedding.api_base")
        model = embedding.get("model", "bge-m3")
        api_key = "ollama"
    else:
        base_url = os.getenv("EMBEDDING_BASE_URL", embedding.get("api_base", ""))
        model = os.getenv("EMBEDDING_MODEL", embedding.get("model", "text-embedding-v3"))
        api_key = os.getenv("EMBEDDING_API_KEY", embedding.get("api_key", ""))
    client = OpenAICompatibleEmbeddingClient(
        api_key=api_key,
        base_url=base_url,
        model=model,
        trust_env=not local,
        dimensions=int(embedding.get("dimensions", 1024)),
        batch_size=int(embedding.get("batch_size", 10)),
        timeout=float(embedding.get("timeout", 60)),
        retries=int(embedding.get("retries", 3)),
    )
    paths = get_project_paths()
    index = SQLiteVectorIndex(
        resolve_from_root(
            rag.get("index_path", "./data/vector_store/index.sqlite"),
            paths.runtime_root,
        ),
        client,
    )
    return HybridKnowledgeRetriever(knowledge_dir, rag, client, index)
