"""兼容的关键词检索实现。"""

from email_agent.domain.models import IndexStats, KnowledgeHit
from email_agent.domain.product_apps import matches_app_source
from email_agent.infrastructure.knowledge.loaders import KnowledgeBase


class LexicalKnowledgeRetriever:
    """按型号、中文词项和意图累加得分的本地检索器。"""

    def __init__(self, knowledge_dir, chunk_size: int = 900, chunk_overlap: int = 120):
        """保留分片配置并加载本地知识，供后续搜索和重建使用。"""
        self.knowledge_dir = knowledge_dir  # 重建时重新扫描的知识目录
        self.chunk_size = chunk_size  # 传给知识加载器的分片字符数
        self.chunk_overlap = chunk_overlap  # 相邻片段之间保留的上下文字符数
        # 本次检索使用的知识条目快照
        self.store = KnowledgeBase(str(knowledge_dir), chunk_size, chunk_overlap)

    @property
    def entries(self):
        """返回当前知识快照中的问答条目。"""
        return self.store.entries

    @property
    def load_errors(self):
        """提供知识文件加载失败的明细，供工作台展示。"""
        return self.store.load_errors

    def search(
        self, query: str, intent: str = "", top_k: int = 3, *, product_app: str = ""
    ) -> list[KnowledgeHit]:
        """按匹配得分降序选取条目，查询为空或数量上限非正时返回空列表。"""
        if not query.strip() or top_k <= 0:
            return []
        identifiers = self.store._identifiers(query)
        terms = self.store._chinese_terms(query)
        scored = []
        for entry in self.entries:
            text = f"{entry['question']}\n{entry['answer']}".lower()
            # 这里用累加分排序，型号命中的权重高于单个中文词项，分数可以大于 1。
            score = sum(40 for value in identifiers if value in text)
            score += sum(
                8 if term in entry["question"].lower() else 3 for term in terms if term in text
            )
            if intent and intent.lower() in text:
                score += 5
            if score and matches_app_source(
                product_app, entry["source"], entry["section"], entry["answer"]
            ):
                scored.append((score, entry))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [
            KnowledgeHit(
                entry["answer"],
                entry["source"],
                entry["section"],
                score,
                {
                    "chunk_id": entry["chunk_id"],
                    "identifiers": entry["metadata"].get("identifiers", []),
                },
            )
            for score, entry in scored[:top_k]
        ]

    def retrieve(self, query, top_k: int = 3) -> list[KnowledgeHit]:
        """使用结构化查询的合并文本和意图执行关键词检索。"""
        return self.search(query.combined_text, query.intent, top_k, product_app=query.product_app)

    def refresh_local(self) -> KnowledgeBase:
        """检查源文件变更，按需更新并返回本地知识快照。"""
        self.store = self.store.refreshed()
        return self.store

    def rebuild(self) -> IndexStats:
        """重新读取知识目录并返回加载规模及错误。"""
        self.store = KnowledgeBase(str(self.knowledge_dir), self.chunk_size, self.chunk_overlap)
        stats = self.store.get_stats()
        return IndexStats(stats["entries"], stats["sources"], tuple(stats["errors"]))

    def get_stats(self) -> dict:
        """读取当前知识快照的来源分布和条目长度统计。"""
        return self.store.get_stats()
