"""Lease and execute durable mail jobs from the local raw-message spool."""

import asyncio
import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from email_agent.domain.mail_jobs import DeliveryCancelledError, JobStatus


@dataclass(frozen=True)
class JobRunResult:
    job_id: str
    status: JobStatus
    error: str = ""


class MailJobWorker:
    def __init__(
        self,
        store,
        spool,
        *,
        parse_raw_email,
        batch_size: int = 20,
        max_concurrent: int = 3,
        max_attempts: int = 3,
        retry_delays=None,
        lease_seconds: int = 600,
        worker_id: str = "",
        lookback_days: int = 30,
        clock=None,
    ):
        self.store = store
        self.spool = spool
        self.parse_raw_email = parse_raw_email
        self.batch_size = max(1, int(batch_size))
        self.max_concurrent = max(1, int(max_concurrent))
        self.max_attempts = max(1, int(max_attempts))
        self.retry_delays = tuple(retry_delays or (60, 300, 1800))
        self.lease_seconds = max(1, int(lease_seconds))
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:12]}"
        self.lookback_days = max(1, int(lookback_days))
        self.clock = clock or datetime.now

    def _is_stale(self, message) -> bool:
        value = str(getattr(message, "received_at", "") or "").strip()
        received_at = None
        for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                received_at = datetime.strptime(value, pattern)
                break
            except ValueError:
                continue
        if received_at is None:
            # 日期缺失或无法解析时继续处理，避免把有效来信当作过期邮件跳过。
            return False
        return received_at < self.clock() - timedelta(days=self.lookback_days)

    async def run_available(self, handler) -> list[JobRunResult]:
        # batch_size 限制本轮领取数量，max_concurrent 限制同时执行数量。等待执行也会消耗租期。
        claimed = []
        for _ in range(self.batch_size):
            job = self.store.claim_next(self.worker_id, self.lease_seconds)
            if not job:
                break
            claimed.append(dict(job))

        semaphore = asyncio.Semaphore(self.max_concurrent)

        async def execute(job):
            async with semaphore:
                try:
                    raw = self.spool.read(job["raw_path"])
                    # 解析前核对收件时记录的摘要，避免对损坏或错配的邮件生成回复。
                    if hashlib.sha256(raw).hexdigest() != job["raw_sha256"]:
                        raise ValueError("原始邮件校验失败")
                    message = self.parse_raw_email(raw)
                    message.imap_uid = str(job["imap_uid"])
                    if self._is_stale(message):
                        target = JobStatus.SKIPPED_STALE
                    else:
                        target = await handler(message, job["id"])
                    # 投递服务可能已更新任务状态，不能用处理函数的返回值覆盖发送结果。
                    current = self.store.get_job(job["id"])["status"]
                    if current == JobStatus.PROCESSING.value:
                        self.store.complete_job(job["id"], target, actor=self.worker_id)
                    final = self.store.get_job(job["id"])["status"]
                    return JobRunResult(job["id"], JobStatus(final))
                except asyncio.CancelledError:
                    # 进程停止时将取消信号向上传递，未完成的任务交由租约恢复机制处理。
                    raise
                except DeliveryCancelledError as exc:
                    # 另一进程可能已恢复草稿。迟到的任务只读取结果，避免重复入队。
                    current = self.store.get_job(job["id"])["status"]
                    return JobRunResult(job["id"], JobStatus(current), str(exc))
                except Exception as exc:
                    current = self.store.get_job(job["id"])["status"]
                    # 邮件可能已被 SMTP 服务器接受，此时禁止进入普通失败重试流程。
                    if current == JobStatus.AWAITING_CONFIRMATION.value:
                        return JobRunResult(job["id"], JobStatus.AWAITING_CONFIRMATION, str(exc))
                    status = self.store.fail_job(
                        job["id"],
                        str(exc),
                        self.max_attempts,
                        self.retry_delays,
                        actor=self.worker_id,
                    )
                    return JobRunResult(job["id"], status, str(exc))

        if not claimed:
            return []
        return list(await asyncio.gather(*(execute(job) for job in claimed)))
