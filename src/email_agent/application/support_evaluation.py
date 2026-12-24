"""用预先标注的中英售后问题评测检索。只返回统计值和匿名编号。"""

import json
import re
from pathlib import Path

from email_agent.domain.models import RetrievalQuery

# 每个标注问题都要分别评估中文和英文表述。
_LANGUAGES = ("zh", "en")


def _chunk_ids(value) -> set[str]:
    """校验标注的片段编号列表，按 32 位小写十六进制格式检查并去重。"""
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not re.fullmatch(r"[a-f0-9]{32}", item) for item in value
    ):
        raise ValueError
    return set(value)


def _read_pairs(path: Path) -> list[dict]:
    """整份语料先校验，避免漏标答案被当成无答案样本。"""
    pairs = []
    seen = set()
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip():
            continue
        try:
            pair = json.loads(line)
            code = pair["id"]
            if not re.fullmatch(r"[SN][0-9]{2}", code) or code in seen:
                raise ValueError
            for lang in _LANGUAGES:
                if not isinstance(pair[lang], str) or not pair[lang].strip():
                    raise ValueError
            topic = _chunk_ids(pair["topic_ids"])
            evidence = _chunk_ids(pair["evidence_ids"])
            if pair["answerable"] is not bool(evidence) or bool(topic) and not evidence:
                raise ValueError
            if code.startswith("S") != pair["answerable"]:
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise ValueError(f"售后评测集第 {number} 行格式、编号或标注无效") from None
        seen.add(code)
        pairs.append(pair)
    if not pairs:
        raise ValueError("售后评测集为空")
    return pairs


def _metrics(rows: list[dict]) -> dict:
    """剔除标注失效的样本，分别统计有依据问题的命中率及无答案问题的误召回率。"""
    active = [row for row in rows if not row["stale"]]
    positive = [row for row in active if row["answerable"]]
    negative = [row for row in active if not row["answerable"]]

    def mean(samples, field):
        """对有效样本的命中标记或排名倒数取平均值。"""
        # 当前分组没有对应样本时，零命中率和未测量的含义不同。
        return sum(row[field] for row in samples) / len(samples) if samples else None

    return {
        "cases": len(rows),
        "evaluated": len(active),
        "answerable": len(positive),
        "negative": len(negative),
        "hit_at_1": mean(positive, "top_one"),
        "hit_at_3": mean(positive, "top_three"),
        # 主题关键词命中不代表可以作答，单独衡量有效依据能否排在首位或前三。
        "evidence_hit_at_1": mean(positive, "first_evidence"),
        "evidence_hit_at_3": mean(positive, "evidence"),
        # 首条有效依据越靠前，平均倒数排名越高。前三条未命中的正例按零分计算。
        "evidence_mrr_at_3": mean(positive, "reciprocal_rank"),
        "false_positive_rate": mean(negative, "false_positive"),
        "degraded": sum(row["degraded"] for row in active),
        "stale_ids": [row["id"] for row in rows if row["stale"]],
        "degraded_ids": [row["id"] for row in active if row["degraded"]],
        "missed_topic_ids": [row["id"] for row in positive if not row["top_three"]],
        "false_positive_ids": [row["id"] for row in negative if row["false_positive"]],
        # 未找到回答依据的正例和误召回的负例，用于追踪需复核的样本。
        "failed_ids": [
            row["id"]
            for row in active
            if (row["answerable"] and not row["evidence"]) or row["false_positive"]
        ],
    }


def evaluate_support_cases(retriever, path: str | Path) -> dict:
    """分别评估问题定位、回答依据、无答案误召回及回退情况。

    同一问题有时拆为症状、关键词、排查步骤等多个片段。只有命中预先标注的
    原因、处理步骤或规格资料才计入回答依据。资料变更后先复核失效编号。
    """
    pairs = _read_pairs(Path(path))
    available = {entry["chunk_id"] for entry in retriever.entries}
    rows = []
    for pair in pairs:
        evidence = set(pair["evidence_ids"])
        topic = set(pair["topic_ids"]) | evidence
        for lang in _LANGUAGES:
            row = {
                "id": f"{pair['id']}-{lang}",
                "lang": lang,
                "answerable": pair["answerable"],
                # 任一标注片段已经不在当前索引中时，跳过这条样本。
                "stale": not topic.issubset(available),
            }
            rows.append(row)
            if row["stale"]:
                continue
            hits = retriever.retrieve(RetrievalQuery(pair[lang]), top_k=3)
            ids = [hit.metadata.get("chunk_id") for hit in hits[:3]]
            rank = next((i for i, key in enumerate(ids, 1) if key in evidence), None)
            trace = getattr(retriever, "last_trace", {}) or {}
            row.update(
                top_one=bool(ids and ids[0] in topic),
                top_three=bool(topic.intersection(ids)),
                first_evidence=rank == 1,
                evidence=rank is not None,
                reciprocal_rank=1.0 / rank if rank else 0.0,
                false_positive=not pair["answerable"] and bool(ids),
                degraded=bool(trace.get("degraded_reason") or trace.get("mode") == "bm25"),
            )
    return {
        **_metrics(rows),
        "by_language": {
            lang: _metrics([row for row in rows if row["lang"] == lang]) for lang in _LANGUAGES
        },
    }
