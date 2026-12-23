"""兼容 OpenAI 向量接口，支持本机 Ollama 和远程服务。"""

import math
import threading
import time
from array import array

import httpx


class _EmbeddingFailure(RuntimeError):
    """仅携带可展示的错误，不在检索记录中保存 URL、响应体或原始异常。"""

    def __init__(self, message: str, *, retryable: bool = False, cooldown: int = 30):
        """记录可展示的失败原因及本次故障允许的重试策略。"""
        super().__init__(message)
        self.retryable = retryable  # 是否允许在本次请求内继续重试
        self.cooldown = cooldown  # 本次失败后暂停普通请求的秒数


class OpenAICompatibleEmbeddingClient:
    """批量生成文本向量，服务故障时暂停普通请求并允许单次恢复检查。"""

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        dimensions: int = 1024,
        batch_size: int = 10,
        timeout: float = 60,
        retries: int = 3,
        trust_env: bool = True,
    ):
        """规范接口参数和批次大小，初始化当前进程的故障与复检状态。"""
        self.api_key = api_key.strip()  # 接口认证值，本机 Ollama 使用占位值
        self.base_url = base_url.rstrip("/")  # 兼容接口根地址，调用时追加 /embeddings
        self.model = model  # 用于生成文档和查询向量的模型名
        self.dimensions = int(dimensions)  # 每条向量必须包含的数值个数
        self.batch_size = min(max(1, int(batch_size)), 10)  # 每批文本条数，限制在 1 至 10 条
        self.timeout = float(timeout)  # 普通请求的超时配置，单位为秒
        self.retries = max(1, int(retries))  # 普通请求最多尝试次数，含首次请求
        self.trust_env = trust_env  # 是否允许 HTTP 客户端读取系统代理等环境设置
        self.disabled_reason = ""  # 最近一次暂停向量请求的原因，恢复后清空
        self._retry_at = 0.0  # 允许复检的单调时钟时间点，单位为秒
        self._checking = False  # 是否已有请求在探测服务恢复情况
        self._revision = 0  # 服务状态版本，用于识别较早发出的请求
        self._lock = threading.Lock()  # 保护冷却状态和复检标记，不覆盖网络请求

    @property
    def available(self) -> bool:
        """冷却结束后允许下一次真实请求验证恢复，无需重启或后台定时器。"""
        with self._lock:
            if not (self.api_key and self.base_url and self.model):
                return False
            return not self.disabled_reason or (
                not self._checking and time.monotonic() >= self._retry_at
            )

    @property
    def retry_after_seconds(self) -> int:
        """返回距下一次普通请求可复检的剩余秒数，向上取整。"""
        with self._lock:
            return max(0, math.ceil(self._retry_at - time.monotonic()))

    def health_check(self) -> dict:
        """手动探测可跳过冷却。仅请求固定样例，避免向服务提交业务数据。"""
        started = time.monotonic()
        try:
            self._request(["Embedding health check"], probe=True)
        except RuntimeError as exc:
            ok, message = False, str(exc)
        else:
            ok, message = True, "向量服务连接正常，维度校验通过"
        return {
            "ok": ok,
            "message": message,
            "dimensions": self.dimensions,
            "latency_ms": round((time.monotonic() - started) * 1000),
            "retry_after_seconds": self.retry_after_seconds,
        }

    def embed(self, texts: list[str]) -> list[list[float]]:
        """按批次请求文本向量，返回顺序与输入文本一一对应。"""
        output = []
        for start in range(0, len(texts), self.batch_size):
            output.extend(self._request(texts[start : start + self.batch_size]))
        return output

    def embed_query(self, text: str) -> list[float]:
        """为单条检索文本生成与知识库同维度的查询向量。"""
        return self.embed([text])[0]

    def _request(self, texts: list[str], *, probe: bool = False) -> list[list[float]]:
        """执行一批请求，普通请求按错误类型重试，复检只尝试一次并更新冷却状态。"""
        # 只锁定状态转换。故障期间仅允许一项复检，其他查询可直接走 BM25。
        with self._lock:
            if not (self.api_key and self.base_url and self.model):
                raise RuntimeError("Embedding API 未配置")
            if not probe and time.monotonic() < self._retry_at:
                raise RuntimeError(self.disabled_reason)
            checking = probe or bool(self.disabled_reason)
            if checking:
                if self._checking:
                    raise RuntimeError("向量服务检查进行中")
                self._checking = True
            revision = self._revision

        try:
            attempts = 1 if checking else self.retries
            timeout = min(self.timeout, 12.0) if checking else self.timeout
            for attempt in range(attempts):
                try:
                    vectors = self._post(texts, timeout)
                    break
                except _EmbeddingFailure as exc:
                    if not exc.retryable or attempt + 1 >= attempts:
                        raise
                    time.sleep(2**attempt)
        except _EmbeddingFailure as exc:
            with self._lock:
                # 并发旧请求的迟到错误不可覆盖一次较新的成功复检。
                if checking or revision == self._revision:
                    self.disabled_reason = str(exc)
                    self._retry_at = time.monotonic() + exc.cooldown
                    self._revision += 1
            raise
        else:
            if checking:
                with self._lock:
                    self.disabled_reason = ""
                    self._retry_at = 0.0
                    self._revision += 1
            return vectors
        finally:
            if checking:
                with self._lock:
                    self._checking = False

    def _post(self, texts: list[str], timeout: float) -> list[list[float]]:
        """调用兼容接口并检查返回数量、顺序、维度及单精度向量的有效性。"""
        try:
            response = httpx.post(
                f"{self.base_url}/embeddings",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": self.model,
                    "input": texts,
                    "dimensions": self.dimensions,
                    "encoding_format": "float",
                },
                timeout=timeout,
                trust_env=self.trust_env,
            )
        except httpx.TimeoutException:
            raise _EmbeddingFailure("向量服务请求超时", retryable=True) from None
        except (httpx.HTTPError, OSError, RuntimeError):
            raise _EmbeddingFailure("无法连接向量服务，请检查服务状态", retryable=True) from None
        except (httpx.InvalidURL, ValueError):
            raise _EmbeddingFailure("向量服务地址或配置错误") from None

        status = response.status_code
        if status in (401, 403):
            raise _EmbeddingFailure(f"Embedding 鉴权失败（HTTP {status}）", cooldown=300)
        if status == 404:
            raise _EmbeddingFailure("向量模型或接口不存在（HTTP 404）")
        if not 200 <= status < 300:
            raise _EmbeddingFailure(
                f"向量服务请求失败（HTTP {status}）",
                retryable=status in (408, 429) or status >= 500,
            )
        try:
            rows = response.json()["data"]
            if not isinstance(rows, list) or len(rows) != len(texts):
                raise _EmbeddingFailure("Embedding 返回数量与输入不一致")
            # 按输入序号复原批次，并拒绝重复、缺失或越界序号。
            rows.sort(key=lambda item: item["index"])
            vectors = []
            for index, row in enumerate(rows):
                if type(row["index"]) is not int or row["index"] != index:
                    raise _EmbeddingFailure("Embedding 返回序号与输入不一致")
                vector = row["embedding"]
                if not isinstance(vector, list) or len(vector) != self.dimensions:
                    raise _EmbeddingFailure("Embedding 返回维度与配置不一致")
                if any(type(value) not in (int, float) for value in vector):
                    raise _EmbeddingFailure("Embedding 返回无效向量")
                # 校验 SQLite 实际保存的单精度表示，避免写入时溢出或下溢成全零。
                stored = array("f", vector)
                if not any(stored) or not all(map(math.isfinite, stored)):
                    raise _EmbeddingFailure("Embedding 返回无效向量")
                vectors.append(vector)
            return vectors
        except (KeyError, TypeError, ValueError, OverflowError):
            raise _EmbeddingFailure("Embedding 返回数据格式错误") from None
