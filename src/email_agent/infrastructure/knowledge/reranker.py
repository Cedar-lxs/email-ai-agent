"""无需外部模型的 CPU 词项覆盖重排器，并兼容可选 Cross-Encoder。"""

import re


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
