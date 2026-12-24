"""Windows 部署指南配套检查。只向本机 Ollama 请求向量，不启动邮件处理。"""

import argparse
import math
import os
import sqlite3
import sys
from pathlib import Path
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from email_agent.config import load_config
from email_agent.infrastructure.knowledge.embeddings import OpenAICompatibleEmbeddingClient
from email_agent.infrastructure.knowledge.factory import create_retriever
from email_agent.paths import get_project_paths, resolve_from_root

MODEL = "bge-m3"  # 本机向量模型名
URL = "http://127.0.0.1:11434/v1"  # 只允许指南约定的本机 Ollama 地址
INDEX = "data/vector_store/bge-m3.sqlite"  # 独立索引相对于运行数据目录的位置
# 使用固定中英文问题验证同一类设备故障的向量查询。
QUESTIONS = ("交换机重启后端口无法恢复连接", "Switch port link stays down after reboot")


def probe():
    """提交固定查询，检查向量非零、数值有效并记录响应耗时。"""
    client = OpenAICompatibleEmbeddingClient("ollama", URL, MODEL, timeout=120, retries=1)
    for number, question in enumerate(QUESTIONS, 1):
        start = perf_counter()
        vector = client.embed_query(question)
        if not math.isfinite(math.hypot(*vector)) or not any(vector):
            raise ValueError("模型返回了无效向量")
        print(f"probe {number}  dimensions={len(vector)}  seconds={perf_counter() - start:.2f}")


def check_paths(index):
    """确认索引为独立文件，且不含其他模型或维度的向量。"""
    original = index.with_name("index.sqlite")
    if index.is_symlink() or (index.exists() and original.exists() and index.samefile(original)):
        raise ValueError("请为 BGE-M3 使用独立的普通文件")
    if index.is_file() and index.stat().st_size:
        db = sqlite3.connect(index.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            if db.execute(
                "SELECT 1 FROM vectors WHERE model != ? OR dimensions != 1024 LIMIT 1", (MODEL,)
            ).fetchone():
                raise ValueError("目标文件中有其他模型或维度的向量，已停止")
        finally:
            db.close()


def check_index(prepare):
    """准备独立向量库或核验现有配置，重排不能掩盖向量服务的降级。"""
    config = load_config()
    paths = get_project_paths()
    rag = config["rag"]
    index = paths.runtime_root / INDEX
    if prepare:
        # 只覆盖本次运行的内存配置，原有服务继续使用原配置。
        rag.update(mode="hybrid", reranker={"enabled": False})
        rag["embedding"].update(
            provider="ollama",
            api_base=URL,
            model=MODEL,
            dimensions=1024,
            batch_size=1,
            timeout=120,
            retries=1,
        )
    else:
        if rag.get("mode") != "hybrid":
            raise ValueError("请将 rag.mode 设置为 hybrid")
        reranker = rag.get("reranker", {})
        if reranker.get("enabled") and reranker.get("provider") != "local":
            raise ValueError("指南验证仅支持 local 规则重排或关闭重排")
        target = resolve_from_root(rag.get("index_path", ""), paths.runtime_root)
        if target.resolve() != index.resolve() or not index.is_file():
            raise ValueError("请检查 rag.index_path 和独立索引，首次使用请先执行 prepare")
        emb = rag["embedding"]
        if emb.get("provider") != "ollama":
            raise ValueError("请将 rag.embedding.provider 设置为 ollama")
        if (emb.get("model"), emb.get("dimensions"), emb.get("api_base")) != (MODEL, 1024, URL):
            raise ValueError("请核对 config.yaml 中的模型、维度和本地地址")

    check_paths(index)
    # 使用已核对的同一个绝对路径，避免检索器再次解析相对目录。
    rag["index_path"] = str(index.resolve())
    retriever = create_retriever(config, paths.knowledge)
    with retriever.vector_index as store:
        client = retriever.embedding_client
        if (client.base_url, client.model, client.api_key) != (URL, MODEL, "ollama"):
            raise ValueError("实际客户端与本机配置不匹配，已停止")
        chunks = retriever.store.chunks
        if not chunks or retriever.load_errors:
            raise ValueError("知识库为空或有文件解析失败，请先检查知识库")
        if prepare:
            print(f"本机独立建库，共 {len(chunks)} 个片段。请保持窗口打开。", flush=True)
            stats = retriever.rebuild()
            result = retriever.last_rebuild
            if stats.errors or result.get("total") != len(chunks):
                raise ValueError("建库未完成，请检查文档和 Ollama，先重新执行 probe")
            print(f"embedded={result['embedded']}  reused={result['reused']}")
        rows = dict(store.conn.execute("SELECT chunk_id, content_hash FROM vectors"))
        print(f"model={client.model}  vectors={store.count()}  chunks={len(chunks)}")
        if store.count() != len(chunks) or rows != {c.chunk_id: c.content_hash for c in chunks}:
            raise ValueError("索引与当前知识库不一致，请重新执行 prepare")
        for number, question in enumerate(QUESTIONS, 1):
            start = perf_counter()
            hits = retriever.search(question)
            trace = retriever.last_trace
            rank = trace["reranker"]
            print(
                f"query {number}  mode={trace['mode']}  degraded={bool(trace['degraded_reason'])}  "
                f"hits={len(hits)}  reranker={rank['status']}  seconds={perf_counter() - start:.2f}"
            )
            if rank["status"] == "degraded":
                raise ValueError("检索未通过，请检查本地重排配置")
            if trace["mode"] != "hybrid" or trace["degraded_reason"]:
                raise ValueError("检索未通过，请检查 Ollama 和向量索引")


def main():
    """从命令行选择探测、独立建库或核验，成功后再打印放行标记。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("probe", "prepare", "verify"))
    args = parser.parse_args()
    # 仅在本进程绕过代理，避免本地请求被转发到代理服务器。
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    if args.step == "probe":
        probe()
    else:
        check_index(args.step == "prepare")
    print(f"PASS {args.step}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, sqlite3.Error, KeyError) as exc:
        sys.exit(f"FAIL  {exc}")
