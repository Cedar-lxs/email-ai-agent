"""Tavily Web Search 客户端，仅提供临时的外部通用技术参考。"""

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


class TavilyWebSearchClient:
    """仅向 Tavily 发送公开检索词，外部结果不写入本地索引。"""

    PROVIDER = "tavily"
    KEY_ENV = "TAVILY_API_KEY"
    API_BASE = "https://api.tavily.com"

    def __init__(self, config: dict):
        """从配置和环境读取检索参数，限制返回条数和额外重试次数。"""
        self.enabled = bool(config.get("enabled", False))
        # 旧部署可能仍指向其他供应商。地址和凭据必须同时匹配，避免跨服务发送密钥。
        self._configured = (
            config.get("provider", self.PROVIDER) == self.PROVIDER
            and config.get("api_key_env", self.KEY_ENV) == self.KEY_ENV
            and str(config.get("api_base", self.API_BASE)).rstrip("/") == self.API_BASE
        )
        self.api_key = os.getenv(self.KEY_ENV, "").strip()
        self.timeout = float(config.get("timeout", 15))  # 请求超时配置，单位为秒
        # 单次最多检查的候选条数，范围为 1 至 5
        self.max_results = min(5, max(1, int(config.get("max_results", 3))))
        self.retries = min(3, max(0, int(config.get("retries", 1))))  # 首次失败后的额外重试次数，最多三次

    @property
    def available(self) -> bool:
        """检查功能开关和密钥是否就绪，不发起连通性请求。"""
        return self.enabled and self._configured and bool(self.api_key)

    @staticmethod
    def _source_url(url: str) -> str:
        """排除非 HTTPS、携带凭据或无法解析的链接，清除查询参数和片段。"""
        try:
            parsed = urlparse(url)
            host = (parsed.hostname or "").rstrip(".")
        except ValueError:
            return ""
        if parsed.scheme != "https" or not host or parsed.username is not None:
            return ""
        if host.endswith(("facebook.com", "instagram.com", "tiktok.com")):
            return ""
        return parsed._replace(params="", query="", fragment="").geturl()

    def search(self, query: str) -> list[WebSearchResult]:
        """仅提交经过筛选的公开检索词，返回去除查询参数和片段的参考链接。"""
        # 也保护直接使用客户端的调用方，避免绕开邮件处理层后发送任意原文。
        query = public_search_text(query)
        if not self.available or not query:
            return []
        # 只取网页摘要，关闭自动调整深度和答案生成，避免引入额外生成内容。
        params = {
            "query": query[:800],
            "search_depth": "basic",
            "max_results": self.max_results,
            "auto_parameters": False,
            "include_answer": False,
            "include_raw_content": False,
        }
        for attempt in range(self.retries + 1):
            try:
                response = httpx.post(
                    f"{self.API_BASE}/search",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json=params,
                    timeout=self.timeout,
                )
                response.raise_for_status()
                payload = response.json()
                break
            except httpx.HTTPStatusError as exc:
                # 认证、用量或限流错误不立即重试，也不回显第三方响应或凭据。
                status = exc.response.status_code
                if status not in (408, 500, 502, 503, 504) or attempt == self.retries:
                    raise RuntimeError(f"Tavily 搜索失败（HTTP {status}）") from None
            except httpx.RequestError:
                if attempt == self.retries:
                    raise RuntimeError("Tavily 搜索请求失败") from None
            except ValueError:
                raise RuntimeError("Tavily 响应格式错误") from None

        pages = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(pages, list):
            return []
        results = []
        for page in pages[: self.max_results]:
            if not isinstance(page, dict):
                continue
            fields = (page.get("title"), page.get("content"), page.get("url"))
            if not all(isinstance(value, str) for value in fields):
                continue
            title, snippet, url = (value.strip() for value in fields)
            source = self._source_url(url)
            if title and snippet and source:
                results.append(WebSearchResult(title, snippet[:1200], source))
        return results
