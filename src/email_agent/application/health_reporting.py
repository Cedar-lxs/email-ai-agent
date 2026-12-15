"""Sanitized health reporting that never changes business outcomes."""

import inspect
import logging
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, TypeVar

import httpx

T = TypeVar("T")


@dataclass(frozen=True)
class ClassifiedError:
    code: str
    http_status: int | None
    access_or_quota: bool
    safe_summary: str


_SUMMARIES = {
    "timeout": "外部服务请求超时",
    "connection_error": "外部服务连接失败",
    "authentication_failed": "外部服务鉴权失败",
    "quota_exhausted": "外部服务额度或余额不足",
    "access_denied": "外部服务拒绝访问",
    "rate_limited": "外部服务请求频率受限",
    "provider_unavailable": "外部服务暂时不可用",
    "http_error": "外部服务返回异常状态",
    "invalid_response": "外部服务响应格式无效",
    "unexpected_error": "外部操作发生未分类错误",
}


def classify_error(exc: Exception) -> ClassifiedError:
    code = "unexpected_error"
    status = None
    access_or_quota = False
    if isinstance(exc, httpx.TimeoutException):
        code = "timeout"
    elif isinstance(exc, (httpx.ConnectError, httpx.NetworkError)):
        code = "connection_error"
    elif isinstance(exc, httpx.HTTPStatusError):
        status = int(exc.response.status_code)
        # 响应正文仅用于辨别错误类型，告警摘要使用预定义文案，避免带出服务返回的敏感内容。
        body = exc.response.text[:20000].casefold()
        quota_words = ("quota", "balance", "insufficient", "credit", "余额", "额度")
        # HTTP 429 既可能表示限流，也可能表示额度不足，需结合响应正文区分。
        explicit_quota = any(word in body for word in quota_words)
        if status == 401:
            code, access_or_quota = "authentication_failed", True
        elif status == 402:
            code, access_or_quota = "quota_exhausted", True
        elif status == 403:
            code, access_or_quota = "access_denied", True
        elif status == 429 and explicit_quota:
            code, access_or_quota = "quota_exhausted", True
        elif status == 429:
            code = "rate_limited"
        elif status >= 500:
            code = "provider_unavailable"
        else:
            code = "http_error"
    elif isinstance(exc, (ValueError, KeyError, TypeError)):
        text = str(exc).casefold()
        if any(word in text for word in ("json", "response", "payload", "format")):
            code = "invalid_response"
    return ClassifiedError(
        code=code,
        http_status=status,
        access_or_quota=access_or_quota,
        safe_summary=_SUMMARIES[code],
    )


class HealthReporter:
    def __init__(self, store, logger=None):
        self.store = store
        self.logger = logger or logging.getLogger("email_agent")

    def _record(self, *args, **kwargs) -> None:
        try:
            self.store.record_event(*args, **kwargs)
        except Exception as exc:
            # 监控写入失败时仅记录异常类型，避免影响原有邮件处理结果。
            self.logger.warning("Health event persistence failed: %s", exc.__class__.__name__)

    def success(
        self, component: str, operation: str, *, provider: str = "", metadata: dict | None = None
    ) -> None:
        self._record(component, operation, "success", provider=provider, metadata=metadata)

    def failure(
        self,
        component: str,
        operation: str,
        exc: Exception,
        *,
        provider: str = "",
        metadata: dict | None = None,
    ) -> ClassifiedError:
        classified = classify_error(exc)
        safe_metadata = dict(metadata or {})
        safe_metadata["error_class"] = exc.__class__.__name__
        self._record(
            component,
            operation,
            "failure",
            provider=provider,
            error_code=classified.code,
            http_status=classified.http_status,
            metadata=safe_metadata,
        )
        return classified

    def track(
        self, component: str, operation: str, callback: Callable[[], T], *, provider: str = ""
    ) -> T:
        started = time.monotonic()
        try:
            result = callback()
        except Exception as exc:
            self.failure(
                component,
                operation,
                exc,
                provider=provider,
                metadata={"duration_ms": round((time.monotonic() - started) * 1000)},
            )
            raise
        # 拿到协程时业务操作还没有完成，需改用 track_async 等待结果再记录成功。
        if inspect.isawaitable(result):
            raise TypeError("track received an awaitable; use track_async")
        self.success(
            component,
            operation,
            provider=provider,
            metadata={"duration_ms": round((time.monotonic() - started) * 1000)},
        )
        return result

    async def track_async(
        self,
        component: str,
        operation: str,
        callback: Callable[[], Awaitable[T]],
        *,
        provider: str = "",
    ) -> T:
        started = time.monotonic()
        try:
            result = await callback()
        except Exception as exc:
            self.failure(
                component,
                operation,
                exc,
                provider=provider,
                metadata={"duration_ms": round((time.monotonic() - started) * 1000)},
            )
            raise
        self.success(
            component,
            operation,
            provider=provider,
            metadata={"duration_ms": round((time.monotonic() - started) * 1000)},
        )
        return result
