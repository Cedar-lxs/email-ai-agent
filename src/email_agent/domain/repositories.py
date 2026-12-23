"""应用层依赖的知识检索协议与上下文格式化。"""

from typing import Protocol

from email_agent.domain.models import IndexStats, KnowledgeHit, RetrievalQuery


# 关键词检索和混合检索共用这组接口。邮件处理可传入带型号和摘要的结构化查询。
class KnowledgeRetriever(Protocol):
    """供邮件处理服务调用的知识检索接口。"""

    knowledge_dir: object  # 知识文件所在的目录
    load_errors: list[str]  # 最近一次加载知识资料时记录的问题

    def search(self, query: str, intent: str = "", top_k: int = 3) -> list[KnowledgeHit]:
        """用文本和可选意图查询，最多返回 top_k 条证据。"""
        ...

    def retrieve(self, query: RetrievalQuery, top_k: int = 3) -> list[KnowledgeHit]:
        """使用带有摘要、关键词和型号的查询筛选证据。"""
        ...

    def rebuild(self) -> IndexStats:
        """重建当前索引，返回条目数、来源数和加载错误。"""
        ...


class KnowledgeContextFormatter:
    """将检索结果整理成回复模型可引用的证据段落。"""

    @staticmethod
    def format(hits: list[KnowledgeHit]) -> str:
        """按命中顺序编号并保留出处，未命中时返回空字符串。"""
        blocks = []
        for index, hit in enumerate(hits, 1):
            # 为每段证据保留来源、章节和型号，帮助模型区分相似产品的说明。
            identifiers = ", ".join(hit.metadata.get("identifiers", []))
            identity = f" | 型号/标识: {identifiers}" if identifiers else ""
            blocks.append(
                f"[证据 {index} | 来源: {hit.source} | 章节: {hit.section}{identity}]\n"
                f"{hit.content}"
            )
        return "\n\n---\n\n".join(blocks)
