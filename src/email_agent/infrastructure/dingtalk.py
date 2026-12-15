"""Safe DingTalk robot transport with optional request signing."""

import base64
import hashlib
import hmac
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx


@dataclass(frozen=True)
class DingTalkResult:
    ok: bool
    response_code: int | None
    error_code: str
    safe_summary: str


class DingTalkNotifier:
    def __init__(
        self,
        webhook_url: str,
        secret: str = "",
        timeout_seconds: int = 10,
        retries: int = 2,
        clock_ms=None,
        client=None,
        enabled: bool = True,
    ):
        self.webhook_url = str(webhook_url or "").strip()
        self._secret = str(secret or "")
        self.enabled = bool(enabled)
        self.timeout_seconds = max(1, int(timeout_seconds))
        self.retries = max(0, int(retries))
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.client = client or httpx.Client()

    @property
    def configured(self) -> bool:
        return self.enabled and bool(self.webhook_url)

    def _signed_url(self) -> str:
        if not self._secret:
            return self.webhook_url
        timestamp = str(int(self.clock_ms()))
        digest = hmac.new(
            self._secret.encode("utf-8"),
            f"{timestamp}\n{self._secret}".encode("utf-8"),
            hashlib.sha256,
        ).digest()
        query = urlencode(
            {
                "timestamp": timestamp,
                "sign": base64.b64encode(digest).decode("utf-8"),
            }
        )
        separator = "&" if "?" in self.webhook_url else "?"
        return f"{self.webhook_url}{separator}{query}"

    @staticmethod
    def _payload(message: dict) -> dict:
        title = str(message.get("title") or "运行监控通知")[:100]
        text = str(message.get("text") or title)[:10000]
        return {
            "msgtype": "markdown",
            "markdown": {"title": title, "text": text},
        }

    def send(self, message: dict) -> DingTalkResult:
        if not self.configured:
            return DingTalkResult(False, None, "not_configured", "钉钉通知尚未配置")
        result = DingTalkResult(False, None, "transport_error", "钉钉通知发送失败")
        for _ in range(self.retries + 1):
            try:
                response = self.client.post(
                    self._signed_url(),
                    json=self._payload(message),
                    timeout=self.timeout_seconds,
                )
                status = int(response.status_code)
                if not 200 <= status < 300:
                    result = DingTalkResult(False, status, "http_error", "钉钉服务返回异常状态")
                    continue
                try:
                    data = response.json()
                except (TypeError, ValueError):
                    result = DingTalkResult(
                        False, status, "invalid_response", "钉钉服务响应格式无效"
                    )
                    continue
                if not isinstance(data, dict):
                    result = DingTalkResult(
                        False, status, "invalid_response", "钉钉服务响应格式无效"
                    )
                    continue
                # HTTP 请求成功后仍需检查机器人返回码，只有 errcode 为 0 才表示通知已被接受。
                errcode = data.get("errcode")
                if errcode != 0:
                    result = DingTalkResult(
                        False,
                        status,
                        f"dingtalk_{str(errcode)[:40]}",
                        "钉钉机器人拒绝了通知",
                    )
                    continue
                return DingTalkResult(True, status, "", "钉钉通知已发送")
            except httpx.TimeoutException:
                result = DingTalkResult(False, None, "timeout", "钉钉通知请求超时")
            except httpx.HTTPError:
                result = DingTalkResult(False, None, "connection_error", "钉钉通知连接失败")
            except Exception:
                result = DingTalkResult(False, None, "transport_error", "钉钉通知发送失败")
        return result
