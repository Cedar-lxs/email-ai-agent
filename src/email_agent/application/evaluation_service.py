"""RAG 索引构建、检索调试与离线质量评测。"""

import json
import re
from pathlib import Path

from email_agent.domain.models import RetrievalQuery


class RetrievalEvaluator:
    """从现有知识条目生成检索样本，离线评估片段和来源命中情况。"""

    def __init__(self, retriever):
        """指定生成样本和执行检索所用的知识库。"""
        # 提供索引条目及与实际检索相同的查询接口。
        self.retriever = retriever

    def generate_cases(self, limit: int = 100) -> list[dict]:
        """按查询文本去重，为每个样本保留目标片段、来源和章节。"""
        cases = []
        seen = set()
        for entry in self.retriever.entries:
            query = self._evaluation_query(entry)
            if not query or query in seen:
                continue
            seen.add(query)
            cases.append(
                {
                    "query": query,
                    "expected_chunk_id": entry["chunk_id"],
                    "expected_source": entry["source"],
                    "section": entry["section"],
                }
            )
            if len(cases) >= limit:
                break
        return cases

    @staticmethod
    def _evaluation_query(entry: dict) -> str:
        """优先选用具体的问题标题，标题过于宽泛时改用清理后的正文片段。"""
        title = entry["question"].strip("# ").strip()
        if len(title) >= 3 and not RetrievalEvaluator._is_generic_title(title):
            return title
        # 文件名或通用标题缺少问题信息，改取正文片段构造评测查询。
        content = re.sub(r"[`*_#>|]", " ", entry.get("answer", ""))
        content = re.sub(r"\s+", " ", content).strip()
        return content[:180] if len(content) >= 20 else ""

    @staticmethod
    def _is_generic_title(title: str) -> bool:
        """根据文件名、版本标记或异常长度识别不适合充当测试问题的标题。"""
        lowered = title.lower()
        markers = (
            "faq",
            "sheet",
            "v2.0",
            "v1.0",
            ".docx",
            ".xlsx",
            ".pdf",
            "d:\\",
            "文件存储路径",
            "更新计划",
            "知识包",
        )
        return any(marker in lowered for marker in markers) or len(title) > 100

    def save_cases(self, path, limit: int = 100) -> list[dict]:
        """生成样本并按每行一个 JSON 对象的格式覆盖写入目标文件。"""
        cases = self.generate_cases(limit)
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "\n".join(json.dumps(case, ensure_ascii=False) for case in cases), encoding="utf-8"
        )
        return cases

    def evaluate(self, cases: list[dict], top_k: int = 3) -> dict:
        """统计首位和前三位的片段命中率、平均倒数排名及前三位来源命中率。"""
        hit1 = hit3 = source_hits = 0
        reciprocal = 0.0
        for case in cases:
            hits = self.retriever.retrieve(RetrievalQuery(case["query"]), top_k)
            ids = [hit.metadata.get("chunk_id") for hit in hits]
            sources = [hit.source for hit in hits]
            expected = case["expected_chunk_id"]
            if ids and ids[0] == expected:
                hit1 += 1
            # 排名倒数只统计前三个结果，未命中的样本以零分计入总体平均值。
            if expected in ids[:3]:
                hit3 += 1
                reciprocal += 1 / (ids.index(expected) + 1)
            # 单独评估文档命中率，区分找对文档和定位到目标片段。
            if case["expected_source"] in sources[:3]:
                source_hits += 1
        total = len(cases) or 1
        return {
            "cases": len(cases),
            "hit_at_1": hit1 / total,
            "hit_at_3": hit3 / total,
            "mrr": reciprocal / total,
            "source_hit_at_3": source_hits / total,
        }

    @staticmethod
    def load_cases(path) -> list[dict]:
        """按行解析 UTF-8 评测文件，忽略空行。"""
        return [
            json.loads(line)
            for line in Path(path).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
