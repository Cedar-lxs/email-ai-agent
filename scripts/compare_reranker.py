"""运行 python scripts/compare_reranker.py [--holdout]，在同一批候选上比较重排前后指标。"""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from copy import copy
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.support_evaluation import evaluate_support_cases
from email_agent.infrastructure.knowledge.factory import create_retriever
from email_agent.infrastructure.knowledge.reranker import Reranker
from email_agent.paths import get_project_paths, resolve_from_root


class _Trial:
    """只在本次评测中记录返回的片段编号，统计真正影响前三条结果的查询数。"""

    def __init__(self, retriever, recall, config):
        """共享只读知识快照与召回缓存，隔离各实验的重排器及检索追踪。"""
        self.retriever = copy(retriever)  # 本轮使用的独立排序配置
        self.retriever.recall = recall  # 同一次召回生成的候选，避免重复请求本机模型
        self.retriever.reranker = Reranker(config)  # 不复用运行配置中已加载的模型
        self.entries = retriever.entries  # 用于评测标注的有效性检查
        self.last_trace = {}  # 最近一次查询的降级与重排状态
        self.applied = 0  # 实际至少有两个合格候选并完成重排的查询数
        self.orders = []  # 按题目顺序保存命中编号，不保留正文

    def retrieve(self, query, top_k):
        """复用完整检索流程，保持业务跳过、置信度筛选和线上逻辑一致。"""
        hits = self.retriever.retrieve(query, top_k)
        self.last_trace = self.retriever.last_trace
        self.applied += self.last_trace["reranker"]["status"] == "applied"
        self.orders.append([hit.metadata["chunk_id"] for hit in hits[:3]])
        return hits


def compare_cases(retriever, path: Path, settings: dict) -> dict:
    """先跑未开启重排的基线，再复用相同候选评测指定方案，仅输出指标和匿名题号。"""
    recall = cache(retriever.recall)
    baseline = _Trial(retriever, recall, {"enabled": False})
    selected = _Trial(retriever, recall, {**settings, "enabled": True})
    before = evaluate_support_cases(baseline, path)
    after = evaluate_support_cases(selected, path)
    return {
        "dataset": path.name,
        "reranker": selected.retriever.reranker.describe(),
        "applied": selected.applied,
        "changed_top_3": sum(a != b for a, b in zip(baseline.orders, selected.orders, strict=True)),
        "improved_ids": sorted(set(before["failed_ids"]) - set(after["failed_ids"])),
        "regressed_ids": sorted(set(after["failed_ids"]) - set(before["failed_ids"])),
        "baseline": before,
        "reranked": after,
    }


def run_comparison(holdout: bool, provider: str) -> dict:
    """只读复制原向量库，评测全程使用临时副本与本机 Ollama，不执行向量同步。"""
    paths = get_project_paths()
    # 评测只需要检索参数，不初始化邮箱、AI 和外部搜索凭据。
    rag = yaml.safe_load(paths.config.read_text(encoding="utf-8"))["rag"]
    if rag.get("mode") != "hybrid" or rag.get("embedding", {}).get("provider") != "ollama":
        raise ValueError("对比评测要求 hybrid 模式和本地 Ollama")
    settings = {**rag.get("reranker", {}), "provider": provider}
    cases = (
        paths.root / "evaluation" / ("support_holdout.jsonl" if holdout else "support_cases.jsonl")
    )
    source = resolve_from_root(rag["index_path"], paths.runtime_root).resolve(strict=True)
    with TemporaryDirectory(prefix="rag_eval_") as folder:
        snapshot = Path(folder) / "index.sqlite"
        with (
            closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as conn,
            closing(sqlite3.connect(snapshot)) as destination,
        ):
            conn.backup(destination)
        rag.update(index_path=str(snapshot), reranker={"enabled": False})
        retriever = create_retriever({"rag": rag}, paths.knowledge)
        with retriever.vector_index:
            if retriever.load_errors:
                raise ValueError("知识文件未完整加载，取消对比评测")
            return compare_cases(retriever, cases, settings)


def main() -> int:
    """解析方案和数据集，标注过期、未实际重排或出现降级时返回非零状态码。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--holdout", action="store_true", help="使用独立验收集")
    parser.add_argument("--provider", choices=("local", "cross_encoder"), default="local")
    args = parser.parse_args()
    result = run_comparison(args.holdout, args.provider)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    for metrics in (result["baseline"], result["reranked"]):
        if not metrics["evaluated"] or metrics["degraded"] or metrics["stale_ids"]:
            return 1
    return 0 if result["applied"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
