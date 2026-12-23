"""博查 Web Search 客户端，仅提供临时的外部通用技术参考。"""

import os
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

from email_agent.domain.web_query import public_search_text


@dataclass(frozen=True)
class WebSearchResult:
    """经过链接筛选的外部参考资料，仅保留标题、摘要和来源。"""

    title: str  # 页面标题，供审核时辨识来源
    snippet: str  # 搜索服务返回的内容摘要
    url: str  # 移除查询参数和片段后的来源地址


class BochaWebSearchClient:
    """受限的博查搜索客户端；外部结果不会写入本地索引。"""

    def __init__(self, config: dict):
        """从配置和环境读取检索参数，限制返回条数和额外重试次数。"""
        self.enabled = bool(config.get("enabled", False))  # 是否允许使用外部搜索补充资料
        # 从指定环境变量读取的搜索服务凭据
        self.api_key = os.getenv(str(config.get("api_key_env", "BOCHA_API_KEY")), "").strip()
        # 搜索服务根地址
        self.api_base = str(config.get("api_base", "https://api.bochaai.com")).rstrip("/")
        self.timeout = float(config.get("timeout", 15))  # 请求超时配置，单位为秒
        # 单次最多检查的候选条数，范围为 1 至 5
        self.max_results = min(5, max(1, int(config.get("max_results", 3))))
        self.retries = min(3, max(0, int(config.get("retries", 1))))  # 首次失败后的额外重试次数，最多三次

    @property
    def available(self) -> bool:
        """检查功能开关和密钥是否就绪，不发起连通性请求。"""
        return self.enabled and bool(self.api_key)

    @staticmethod
    def _trusted_url(url: str) -> bool:
        """要求来源使用 HTTPS 且主机名不以指定社交平台域名结尾。"""
        host = urlparse(url).hostname or ""
        if not host or not url.startswith("https://"):
            return False
        return not host.endswith(("facebook.com", "instagram.com", "tiktok.com"))

    def search(self, query: str) -> list[WebSearchResult]:
        """仅提交经过筛选的公开检索词，返回去除查询参数和片段的参考链接。"""
        # 也保护直接使用客户端的调用方，避免绕开邮件处理层后发送任意原文。
        query = public_search_text(query)
        if not self.available or not query:
            return []
        payload = None
        for _ in range(self.retries + 1):
            try:
                response = httpx.post(
                    f"{self.api_base}/v1/web-search",
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json={"query": query[:800], "count": self.max_results, "summary": True},
                    timeout=self.timeout,
                )
                response.raise_for_status()
                payload = response.json()
                break
            except (httpx.HTTPError, ValueError):
                continue
        if payload is None:
            raise RuntimeError("博查 Web Search 请求失败")
        data = payload.get("data", payload)
        # 兼容服务返回的不同字段命名，统一提取标题、摘要和来源链接。
        pages = data.get("webPages", {}).get(
            "value", data.get("web_pages", data.get("results", []))
        )
        if not isinstance(pages, list):
            return []
        results = []
        for page in pages[: self.max_results]:
            if not isinstance(page, dict):
                continue
            title = str(page.get("name") or page.get("title") or "").strip()
            snippet = str(
                page.get("snippet") or page.get("summary") or page.get("content") or ""
            ).strip()
            url = str(page.get("url") or page.get("link") or "").strip()
            if title and snippet and self._trusted_url(url):
                # 外部链接的查询参数和片段可能携带请求标识，不能带入回复上下文或审计。
                parsed = urlparse(url)
                if parsed.username is not None or parsed.password is not None:
                    continue
                source = parsed._replace(params="", query="", fragment="").geturl()
                results.append(WebSearchResult(title, snippet[:1200], source))
        return results
