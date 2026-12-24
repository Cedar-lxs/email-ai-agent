"""无需外部模型的 CPU 词项覆盖重排器，并兼容可选 Cross-Encoder。"""

import math
import operator
import re

from email_agent.paths import resolve_from_root

# 同来源、同主题内，将处理依据排在描述之前，保留限制条件、规格和风险提示原有位置。
DESCRIPTIONS = {"检索关键词", "客户常见中文表达", "客户常见英文表达", "中文标准问题", "问题标题"}
GUIDANCE = {"已确认的可能原因", "通用解决方案", "标准英文回复参考"}


class TokenOverlapReranker:
    """无需模型服务，按候选正文覆盖查询词项的比例重排。"""

    @staticmethod
    def _tokens(text: str) -> set[str]:
        """提取去重的英文词、数字和中文二至三字片段。"""
        text = text.lower()
        tokens = set(re.findall(r"[a-z][a-z0-9]*(?:[-_/\.][a-z0-9]+)*|\d+(?:\.\d+)?", text))
        for sequence in re.findall(r"[\u4e00-\u9fff]+", text):
            tokens.update(sequence[index : index + 2] for index in range(max(0, len(sequence) - 1)))
            tokens.update(sequence[index : index + 3] for index in range(max(0, len(sequence) - 2)))
        return tokens

    def rerank(self, query: str, documents: list[str]):
        """按覆盖率降序返回得分及原文档下标，便于回填候选记录。"""
        query_tokens = self._tokens(query)
        results = []
        for index, document in enumerate(documents):
            document_tokens = self._tokens(document)
            # 按查询词的覆盖比例评分，重复出现同一个词不会增加得分。
            score = len(query_tokens & document_tokens) / max(1, len(query_tokens))
            results.append({"index": index, "score": score})
        return sorted(results, key=lambda item: item["score"], reverse=True)


class Reranker:
    """只改变前若干条合格证据的顺序，保留召回置信度与原始候选。"""

    def __init__(self, config: dict):
        """显式选择本地规则或离线交叉编码器，兼容只填写模型名的旧配置。"""
        self.enabled = bool(config.get("enabled", False))  # 是否启用二次排序
        default = "cross_encoder" if config.get("model") else "local"
        self.provider = config.get("provider", default)  # 配置的重排方式，降级时也保留原始选择
        # 达到置信度门槛后最多参与重排的条数，非法配置不会阻断主检索。
        try:
            self.top_n = int(config.get("top_n", 12))
        except (TypeError, ValueError, OverflowError):
            self.top_n = 0
        self.model = None  # 仅交叉编码器模式加载模型，本地规则不依赖深度学习框架
        self.status = "disabled"  # 初始化状态，单次推理结果记录在检索追踪中
        self.reason = ""  # 仅记录安全的降级说明，避免暴露模型路径和查询内容
        if not self.enabled:
            return
        if self.provider not in ("local", "cross_encoder") or self.top_n < 2:
            self.status = "degraded"
            self.reason = "重排配置无效"
            return
        if self.provider == "cross_encoder":
            try:
                self.model = self._load_model(config)
            except Exception:  # noqa: BLE001 - 隔离可选模型库及其运行时的加载异常
                self.status = "degraded"
                self.reason = "本地交叉编码器未加载，请检查模型目录及依赖"
                return
        self.status = "ready"

    @staticmethod
    def _load_model(config):
        """只允许从已经准备好的本地目录加载模型，缺少文件或依赖时回到基线。"""
        if not config.get("model_path") or not config.get("model"):
            raise ValueError("交叉编码器需要模型名和本地目录")
        folder = resolve_from_root(config["model_path"]).resolve(strict=True)
        if not folder.is_dir():
            raise ValueError("交叉编码器模型目录无效")
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        return TextCrossEncoder(
            model_name=config["model"], specific_model_path=str(folder), local_files_only=True
        )

    def describe(self) -> dict:
        """报告配置及加载状态，不返回模型文件路径或异常原文。"""
        return {
            "provider": self.provider,
            "status": self.status,
            "top_n": self.top_n,
            "reason": self.reason,
        }

    @staticmethod
    def _local_order(query, rows):
        """同主题、同型号内部调整依据优先级，保留不同主题和限制条件的原有位置。"""
        # 用原始来信计算词项覆盖，避免把检索扩展词误当成用户明确提出的问题。
        tokens = TokenOverlapReranker()
        scores = [0.0] * len(rows)
        for result in tokens.rerank(query, [item["content"] for _, item, _ in rows]):
            pos = result["index"]
            scores[pos] = 0.90 * rows[pos][0] + 0.10 * result["score"]

        order = list(range(len(rows)))
        groups = {}
        evidence = set()
        for pos, (_, item, signals) in enumerate(rows):
            parent, sep, label = item["section"].rpartition(" > ")
            # 加载器为长章节追加片段号，组内只比较同一篇文章的同型号片段。
            label = re.sub(r"（片段 \d+）$", "", label)
            if not sep or (label not in DESCRIPTIONS and label not in GUIDANCE):
                continue
            topic = item["source"], parent, tuple(signals.get("identifier_matches", ()))
            groups.setdefault(topic, []).append(pos)
            if label in GUIDANCE:
                evidence.add(pos)

        for positions in groups.values():
            # 只在依据之间比较覆盖分，症状和关键词之间保留原始相对顺序。
            ranked = sorted(
                positions, key=lambda pos: scores[pos] if pos in evidence else -1, reverse=True
            )
            for slot, pos in zip(positions, ranked, strict=True):
                order[slot] = pos
        return order, scores

    def _model_order(self, query, rows):
        """兼容按输入顺序输出分值的 FastEmbed 及返回下标的实现，整批校验后排序。"""
        docs = [item["content"] for _, item, _ in rows]
        scores = [None] * len(docs)
        for pos, value in enumerate(self.model.rerank(query, docs)):
            if isinstance(value, dict):
                pos, value = operator.index(value["index"]), value["score"]
            elif hasattr(value, "score"):
                pos, value = operator.index(value.index), value.score
            if not 0 <= pos < len(docs) or scores[pos] is not None:
                raise ValueError("重排结果下标越界或重复")
            scores[pos] = float(value)
        if any(value is None or not math.isfinite(value) for value in scores):
            raise ValueError("重排结果不完整或分值无效")
        order = sorted(range(len(docs)), key=scores.__getitem__, reverse=True)
        return order, scores

    def rerank(self, query, rows, threshold):
        """只重排已通过阈值的候选前缀，故障时原样返回，不回填部分得分。"""
        trace = self.describe()
        if self.status != "ready":
            return rows, trace
        # 调用方已按置信度排列，仅允许达标片段之间换位。
        count = 0
        for confidence, _, _ in rows[: self.top_n]:
            if confidence < threshold:
                break
            count += 1
        trace["count"] = count
        if count < 2:
            return rows, {**trace, "status": "skipped"}
        try:
            rank = self._local_order if self.provider == "local" else self._model_order
            order, scores = rank(query, rows[:count])
            result = []
            for pos in order:
                confidence, item, signals = rows[pos]
                result.append((confidence, item, {**signals, "rerank_score": scores[pos]}))
            return result + rows[count:], {
                **trace,
                "status": "applied",
                "changed": order != list(range(count)),
            }
        except Exception:  # noqa: BLE001 - 隔离第三方推理错误，整批保留原始顺序
            return rows, {**trace, "status": "degraded", "reason": "重排计算失败或分值无效"}
