"""支持可选请求签名的钉钉机器人安全传输。"""

import base64
import hashlib
import hmac
import logging
import re
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx


def _safe_request_log(record: logging.LogRecord) -> bool:
    # httpx 在 INFO 日志中记录完整请求 URL，其中包含群令牌和签名。
    # 只拦截钉钉 Webhook 这一类日志，不改变其他 HTTP 请求的日志级别。
    return "oapi.dingtalk.com/robot/send?" not in record.getMessage()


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
        self.webhook_url = str(webhook_url or "")
        self._secret = str(secret or "")
        self.enabled = bool(enabled)
        self.timeout_seconds = max(1, int(timeout_seconds))
        self.retries = max(0, int(retries))
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.client = client if client is not None else httpx.Client(follow_redirects=False)
        logging.getLogger("httpx").addFilter(_safe_request_log)

    @staticmethod
    def valid_webhook(value: str) -> bool:
        """只接受机器人提供的单一令牌地址。签名与时间戳由发送端动态生成。"""
        return isinstance(value, str) and bool(
            re.fullmatch(
                r"https://oapi\.dingtalk\.com/robot/send\?access_token=[a-zA-Z0-9_.~-]+",
                value,
            )
        )

    @property
    def configured(self) -> bool:
        if not self.enabled:
            return False
        if self.valid_webhook(self.webhook_url):
            return True
        # 非网络适配器只可额外使用没有令牌、没有加签密钥的保留域占位地址。
        return (
            not isinstance(self.client, httpx.Client)
            and not self._secret
            and bool(re.fullmatch(r"https://[\w-]+\.invalid/[\w/-]+", self.webhook_url))
        )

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
        return self._send(message, attempts=self.retries + 1)

    def send_once(self, message: dict) -> DingTalkResult:
        """测试通知只提交一次，避免回执丢失时重复打扰群成员。"""
        return self._send(message, attempts=1)

    def _send(self, message: dict, *, attempts: int) -> DingTalkResult:
        if not self.configured:
            if self.enabled and self.webhook_url:
                return DingTalkResult(False, None, "invalid_webhook", "钉钉机器人地址无效")
            return DingTalkResult(False, None, "not_configured", "钉钉通知尚未配置")
        result = DingTalkResult(False, None, "transport_error", "钉钉通知发送失败")
        for _ in range(attempts):
            try:
                response = self.client.post(
                    self._signed_url(),
                    json=self._payload(message),
                    timeout=self.timeout_seconds,
                    follow_redirects=False,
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
                # 业务错误码会落库并返回工作台，禁止把第三方返回的任意文本当成错误码。
                errcode = data.get("errcode") if isinstance(data, dict) else None
                if type(errcode) is not int or not -2147483648 <= errcode <= 2147483647:
                    result = DingTalkResult(
                        False, status, "invalid_response", "钉钉服务响应格式无效"
                    )
                    continue
                # HTTP 请求成功后仍需检查机器人返回码，只有 errcode 为 0 才表示通知已被接受。
                if errcode != 0:
                    result = DingTalkResult(
                        False,
                        status,
                        f"dingtalk_{errcode}",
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
