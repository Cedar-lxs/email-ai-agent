"""BM25、向量召回、RRF 融合与可选本地重排。"""

import math
import re
from collections import Counter, defaultdict

from email_agent.domain.models import IndexStats, KnowledgeHit, RetrievalQuery
from email_agent.infrastructure.knowledge.loaders import KnowledgeBase
from email_agent.infrastructure.knowledge.support_terms import expand_support_query, is_billing_request


class HybridKnowledgeRetriever:
    """结合 BM25、语义向量和产品标识筛选可引用的本地知识。"""

    def __init__(self, knowledge_dir, config: dict, embedding_client=None, vector_index=None):
        """加载本地知识并建立关键词统计，向量客户端和索引由调用方提供。"""
        self.knowledge_dir = knowledge_dir  # 本地知识文件所在目录
        self.config = config  # 当前检索器使用的 RAG 配置
        self.embedding_client = embedding_client  # 生成查询向量并报告服务可用性
        self.vector_index = vector_index  # 存储和检索片段向量的索引
        self.chunk_size = int(config.get("chunk_size", 900))  # 知识正文分片的目标字符数
        self.chunk_overlap = int(config.get("chunk_overlap", 120))  # 相邻分片尽量保留的重叠字符数
        self.lexical_candidates = int(config.get("lexical_candidates", 25))  # 参与融合的 BM25 候选数量上限
        self.vector_candidates = int(config.get("vector_candidates", 25))  # 参与融合的向量候选数量上限
        self.fusion_k = int(config.get("fusion_k", 60))  # 倒数排名融合的平滑常数，值越大，名次差异影响越小
        self.min_confidence = float(config.get("min_confidence", 0.18))  # 允许作为回复证据的最低置信度
        # 当前已加载的本地知识快照
        self.store = KnowledgeBase(str(knowledge_dir), self.chunk_size, self.chunk_overlap)
        # 最近一次检索的命中、候选分数和降级原因
        self.last_trace = {"mode": "hybrid", "degraded_reason": "", "hits": []}
        self.last_rebuild = {}  # 最近一次向量重建的统计或失败原因
        # 配置中的本地重排开关，实际执行取决于重排器是否加载
        self.local_rerank_enabled = bool(config.get("reranker", {}).get("enabled", True))
        self._reranker = self._load_reranker(config.get("reranker", {}))  # 已加载的重排器，未启用时为 None
        self._build_bm25()

    @property
    def entries(self):
        """返回当前本地知识库中的问答条目。"""
        return self.store.entries

    @property
    def load_errors(self):
        """返回最近加载本地知识时记录的文件错误。"""
        return self.store.load_errors

    def _build_bm25(self):
        """按最新知识片段重建分词统计和向量检索使用的有效片段表。"""
        # 按片段 ID 核实向量是否仍对应当前知识正文
        self._active_chunks = {chunk.chunk_id: chunk for chunk in self.store.chunks}
        # documents 保存条目、词频和长度，doc_freq 统计包含每个词项的文档数。
        self.documents, self.doc_freq = [], Counter()
        for entry in self.entries:
            tokens = self._tokens(f"{entry['question']} {entry['answer']}")
            counts = Counter(tokens)
            self.documents.append((entry, counts, len(tokens)))
            self.doc_freq.update(set(tokens))
        # 文档平均词项数，用于 BM25 长度归一化
        self.avg_length = sum(doc[2] for doc in self.documents) / max(1, len(self.documents))

    def search(self, query: str, intent: str = "", top_k: int = 3) -> list[KnowledgeHit]:
        """将纯文本和意图封装成结构化查询，沿用统一的置信度门槛。"""
        return self.retrieve(RetrievalQuery(query, intent=intent), top_k)

    def retrieve(self, query: RetrievalQuery, top_k: int = 5) -> list[KnowledgeHit]:
        """排除明确的计价需求后融合候选并记录筛选依据，向量不可用时保留关键词检索。"""
        original_text = query.combined_text
        if is_billing_request(f"{query.subject}\n{query.text}"):
            self.last_trace = {
                "mode": "business",
                "query": "",
                "hits": [],
                "candidates": [],
                "degraded_reason": "",
            }
            return []
        text = self._expand_query(original_text)
        identifiers = set(query.identifiers or self.store._identifiers(text))
        # 先计算本地候选，向量服务不可用时仍按原置信度门槛筛选 BM25 结果。
        lexical = self._bm25(text, identifiers, self.lexical_candidates)
        vector, degraded = [], ""
        if not self._active_chunks:
            degraded = "本地知识库没有有效片段，已跳过向量查询"
        elif self.embedding_client and self.vector_index and self.embedding_client.available:
            try:
                vector = self.vector_index.search(
                    self.embedding_client.embed_query(text),
                    self.vector_candidates,
                    active_chunks=self._active_chunks,
                )
                if not vector:
                    degraded = "没有匹配当前知识片段的向量索引，已降级到 BM25"
            except Exception:
                reason = getattr(self.embedding_client, "disabled_reason", "")
                degraded = f"{reason or '向量召回不可用'}，已降级到 BM25"
        else:
            reason = getattr(self.embedding_client, "disabled_reason", "")
            degraded = f"{reason or 'Embedding 未配置'}，已降级到 BM25"
        candidates = self._filter_identifiers(self._rrf(lexical, vector), identifiers)
        candidates, rerank_error = self._rerank(text, candidates)
        if rerank_error:
            degraded = "; ".join(value for value in (degraded, rerank_error) if value)
        scored_candidates = []
        for score, item, scores in candidates:
            exact_identifiers = identifiers & set(item.get("identifiers", []))
            confidence = self._confidence(score, scores)
            # 型号等标识精确命中时抬高置信度下限，避免相似故障描述淹没型号证据。
            if exact_identifiers:
                confidence = max(confidence, 0.75 + min(0.2, 0.05 * len(exact_identifiers)))
                scores["identifier_matches"] = sorted(exact_identifiers)
            scored_candidates.append((confidence, item, scores))
        scored_candidates.sort(key=lambda row: row[0], reverse=True)
        scored_candidates = self._prioritize_guidance(scored_candidates, top_k, self.min_confidence)
        hits = []
        for confidence, item, scores in scored_candidates:
            if confidence < self.min_confidence:
                continue
            metadata = {
                **item.get("metadata", {}),
                "chunk_id": item["chunk_id"],
                "identifiers": item.get("identifiers", []),
                **scores,
                "confidence": confidence,
            }
            hits.append(
                KnowledgeHit(item["content"], item["source"], item["section"], confidence, metadata)
            )
            if len(hits) >= top_k:
                break
        self.last_trace = {
            "mode": "hybrid" if vector else "bm25",
            "query": text,
            "degraded_reason": degraded,
            "threshold": self.min_confidence,
            "hits": [
                {
                    "chunk_id": h.metadata.get("chunk_id"),
                    "source": h.source,
                    "section": h.section,
                    "score": h.score,
                }
                for h in hits
            ],
            "candidates": [
                {
                    "chunk_id": item.get("chunk_id"),
                    "source": item.get("source"),
                    "section": item.get("section"),
                    "score": confidence,
                    "lexical_score": scores.get("lexical_score"),
                    "vector_score": scores.get("vector_score"),
                    "accepted": confidence >= self.min_confidence,
                }
                for confidence, item, scores in scored_candidates[:10]
            ],
        }
        return hits

    @staticmethod
    def _prioritize_guidance(ranked, top_k, threshold):
        """优先保留首条命中，在同一篇售后文章内给已达标的排查依据留出位置。"""
        limit = min(top_k, 3)
        if limit < 2 or len(ranked) <= limit:
            return ranked
        best = ranked[0][1]
        parent, sep, _ = best["section"].rpartition(" > ")
        if not sep:
            return ranked
        guidance = {"已确认的可能原因", "通用解决方案", "标准英文回复参考"}
        duplicate = None
        keywords = None
        same_topic = 0
        for pos, (score, item, _) in enumerate(ranked):
            if score < threshold:
                break
            topic, _, label = item["section"].rpartition(" > ")
            if 0 < pos < limit and label == "检索关键词":
                keywords = pos
            if topic != parent or item["source"] != best["source"]:
                continue
            if pos < limit:
                same_topic += 1
            if label in guidance:
                if duplicate is None and same_topic >= 2:
                    duplicate = keywords
                if pos < limit or duplicate is None:
                    break
                # 只替换冗余的症状或关键词，不挤掉限制条件或其他型号的证据。
                result = ranked.copy()
                result[duplicate], result[pos] = result[pos], result[duplicate]
                return result
            if 0 < pos < limit and label in {
                "检索关键词", "客户常见中文表达", "客户常见英文表达", "中文标准问题", "问题标题",
            }:
                duplicate = pos
        return ranked

    def _bm25(self, text: str, identifiers: set[str], limit: int):
        """根据词频、文档长度和型号匹配情况选取关键词候选。"""
        query_counts, total, scored = Counter(self._tokens(text)), len(self.documents), []
        for entry, counts, length in self.documents:
            score = 0.0
            for token, query_weight in query_counts.items():
                frequency = counts.get(token, 0)
                if not frequency:
                    continue
                frequency_docs = self.doc_freq[token]
                idf = math.log(1 + (total - frequency_docs + 0.5) / (frequency_docs + 0.5))
                denominator = frequency + 1.5 * (0.25 + 0.75 * length / max(1, self.avg_length))
                score += idf * frequency * 2.5 / denominator * min(query_weight, 2)
            entry_ids = set(entry["metadata"].get("identifiers", []))
            score += 12 * len(identifiers & entry_ids)
            if score > 0:
                item = {
                    "chunk_id": entry["chunk_id"],
                    "content": entry["answer"],
                    "source": entry["source"],
                    "section": entry["section"],
                    "identifiers": list(entry_ids),
                    "metadata": entry["metadata"],
                }
                scored.append((score, item))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return scored[:limit]

    def _rrf(self, lexical, vector):
        """按片段 ID 合并两路倒数排名得分，保留各自的原始分数和名次。"""
        # BM25 与向量相似度的分值范围不同，按各自排名融合，同一知识片段累加贡献。
        records = defaultdict(lambda: {"score": 0.0, "item": None, "scores": {}})
        for name, results in (("lexical", lexical), ("vector", vector)):
            for rank, (raw_score, item) in enumerate(results, 1):
                record = records[item["chunk_id"]]
                record["score"] += 1 / (self.fusion_k + rank)
                record["item"] = item
                record["scores"].update({f"{name}_score": float(raw_score), f"{name}_rank": rank})
        output = [
            (value["score"], value["item"], {**value["scores"], "fusion_score": value["score"]})
            for value in records.values()
        ]
        return sorted(output, key=lambda row: row[0], reverse=True)

    @staticmethod
    def _filter_identifiers(candidates, identifiers: set[str]):
        """优先保留命中产品标识的候选，未命中时允许继续评估通用资料。"""
        if not identifiers:
            return candidates
        # 有精确匹配时只保留匹配项。全部未匹配时仍保留通用资料供后续评分。
        matched = [row for row in candidates if identifiers & set(row[1].get("identifiers", []))]
        return matched or candidates

    def _rerank(self, query: str, candidates):
        """对前十二条候选执行本地重排，失败时保留融合结果并返回原因。"""
        if not self._reranker or not candidates:
            return candidates, ""
        try:
            documents = [row[1]["content"] for row in candidates[:12]]
            for result in self._reranker.rerank(query, documents):
                if isinstance(result, dict):
                    index, score = int(result["index"]), float(result["score"])
                else:
                    index, score = int(result.index), float(result.score)
                candidates[index][2]["rerank_score"] = score
            return sorted(
                candidates, key=lambda row: row[2].get("rerank_score", -1), reverse=True
            ), ""
        except Exception as exc:
            return candidates, f"本地重排不可用，使用 RRF: {exc}"

    @staticmethod
    def _load_reranker(config):
        """启用重排时优先加载交叉编码器，加载失败则改用本地词项覆盖率。"""
        if not config.get("enabled", False):
            return None
        try:
            from fastembed.rerank.cross_encoder import TextCrossEncoder

            return TextCrossEncoder(model_name=config.get("model"))
        except Exception:
            from email_agent.infrastructure.knowledge.reranker import TokenOverlapReranker

            return TokenOverlapReranker()

    @staticmethod
    def _confidence(_fusion_score, scores):
        """按可用的关键词、向量和重排信号估算置信度，限制单路命中的最高分。"""
        lexical = 1.0 - math.exp(-scores.get("lexical_score", 0) / 18)
        vector = max(0.0, min(1.0, (scores.get("vector_score", 0) - 0.25) / 0.65))
        rerank = max(0.0, min(1.0, scores.get("rerank_score", 0)))
        if "rerank_score" in scores:
            return 0.25 * lexical + 0.25 * vector + 0.5 * rerank
        if "vector_score" in scores and "lexical_score" in scores:
            confidence = 0.45 * lexical + 0.55 * vector
            # 取两路排名中较靠后的名次，只有两路都靠前时才能获得对应加分。
            strongest_rank = max(
                int(scores.get("lexical_rank", 999)), int(scores.get("vector_rank", 999))
            )
            if strongest_rank <= 3:
                confidence += 0.09
            elif strongest_rank <= 5:
                confidence += 0.06
            elif strongest_rank <= 10:
                confidence += 0.03
            return min(0.95, confidence)
        return min(0.70, lexical if "lexical_score" in scores else vector)

    _expand_query = staticmethod(expand_support_query)  # 按售后术语表补充中英文检索词，保留原始描述。

    @staticmethod
    def _tokens(text: str) -> list[str]:
        """提取英文词、数字和中文二至三字片段，保留重复项用于计算词频。"""
        text = text.lower()
        tokens = re.findall(r"[a-z][a-z0-9]*(?:[-_/\.][a-z0-9]+)*|\d+(?:\.\d+)?", text)
        for sequence in re.findall(r"[\u4e00-\u9fff]+", text):
            tokens.extend(sequence[i : i + 2] for i in range(max(0, len(sequence) - 1)))
            tokens.extend(sequence[i : i + 3] for i in range(max(0, len(sequence) - 2)))
        return tokens

    def refresh_local(self) -> KnowledgeBase:
        """常驻收件进程只刷新本地资料，避免与管理端并发发起整库向量请求。"""
        current = self.store.refreshed()
        if current is not self.store:
            self.store = current
            self._build_bm25()
        return current

    def rebuild(self) -> IndexStats:
        """重新加载知识并同步向量，文件加载失败保留原库，向量失败仍更新本地检索。"""
        new_store = KnowledgeBase(str(self.knowledge_dir), self.chunk_size, self.chunk_overlap)
        # 任一文件解析失败就保留现有知识库，避免用不完整的数据替换在线索引。
        if new_store.load_errors:
            return IndexStats(
                len(new_store.entries),
                len({e["source"] for e in new_store.entries}),
                tuple(new_store.load_errors),
            )
        if self.vector_index and self.embedding_client and self.embedding_client.available:
            try:
                self.last_rebuild = self.vector_index.sync(new_store.chunks)
            except Exception as exc:
                # 向量同步失败时记录降级原因，仍用新文档重建本地关键词索引。
                self.last_rebuild = {
                    "status": "degraded",
                    "error": str(exc),
                    "preserved_vectors": self.vector_index.count(),
                }
        elif getattr(self.embedding_client, "disabled_reason", ""):
            # 已配置的服务因鉴权等错误被暂停，仍需保留故障状态，等待真正重建成功。
            self.last_rebuild = {"status": "degraded", "error": "向量服务已暂停"}
        else:
            self.last_rebuild = {"status": "local_only"}
        self.store = new_store
        self._build_bm25()
        return IndexStats(len(self.entries), len({e["source"] for e in self.entries}))

    def get_stats(self) -> dict:
        """汇总本地知识规模、最近的重建结果和向量库状态。"""
        stats = self.store.get_stats()
        stats.update(
            {
                "mode": "hybrid",
                "last_rebuild": self.last_rebuild,
                "vector": self.vector_index.status() if self.vector_index else {},
            }
        )
        return stats
