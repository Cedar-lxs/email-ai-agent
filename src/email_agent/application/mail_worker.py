"""邮件队列的并发领取、失效检查与任务续租。"""

import asyncio
import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from email_agent.domain.mail_jobs import (
    DeliveryCancelledError,
    JobLease,
    JobLeaseLostError,
    JobStatus,
    current_job_lease,
)
from email_agent.domain.models import ParsedEmail
from email_agent.infrastructure.mail_filter_store import filter_reason


@dataclass(frozen=True)
class JobRunResult:
    """单个队列任务本轮结束时的处理结果。"""

    # 任务表主键，同一邮件在重试时沿用此编号。
    job_id: str
    # 本轮退出时的任务状态，可能仍待重试或投递确认。
    status: JobStatus
    # 处理异常或租约丢失的诊断信息，正常完成时为空。
    error: str = ""


class MailJobWorker:
    """并发领取邮件任务，校验原件并在有效租约内提交处理结果。"""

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
        """配置单轮处理容量、失败重试和任务租期。"""
        # 负责领取、续租、状态流转和失败重试登记。
        self.store = store
        # 按任务中保存的路径读取收件时暂存的原文。
        self.spool = spool
        # 将已校验的原始字节解析为业务邮件的回调。
        self.parse_raw_email = parse_raw_email
        # 单轮可领取的任务总数上限。
        self.batch_size = max(1, int(batch_size))
        # 可同时处理的邮件数，上限也受批次大小约束。
        self.max_concurrent = max(1, int(max_concurrent))
        # 包含首次处理在内的尝试次数上限，耗尽后转入死信。
        self.max_attempts = max(1, int(max_attempts))
        # 各轮重试前等待的秒数，按失败次数选择。
        self.retry_delays = tuple(retry_delays or (60, 300, 1800))
        # 处理租期，单位为秒，任务运行期间按租期的三分之一尝试续租。
        self.lease_seconds = max(1, int(lease_seconds))
        # 执行者标识，每次领取另行生成唯一租约凭证。
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:12]}"
        # 允许处理的来信回溯天数，超过期限的邮件直接跳过。
        self.lookback_days = max(1, int(lookback_days))
        # 按当前时间计算来信是否过期。
        self.clock = clock or datetime.now

    def _is_stale(self, message) -> bool:
        """判断收件时间是否早于回溯期限，缺失或无法解析的日期不算过期。"""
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

    async def run_available(self, handler, *, account=None, folder="INBOX") -> list[JobRunResult]:
        """按并发上限处理可领取任务，并按领取顺序返回结果。"""
        # 每个并发槽一次只领取一封邮件。尚未开始的邮件保留在数据库中，不消耗租期。
        claimed = set()
        results = {}

        async def consume():
            """在一个并发槽内逐封领取任务，直至队列为空或批次满额。"""
            while len(claimed) < self.batch_size:
                # 同名进程或同一进程的下一次领取都不能复用旧凭证。
                owner = f"{self.worker_id}/{uuid.uuid4().hex}"
                job = self.store.claim_next(
                    self.worker_id,
                    self.lease_seconds,
                    lease_owner=owner,
                    exclude_ids=claimed,
                    account=account,
                    folder=folder,
                )
                if not job:
                    return
                position = len(claimed)
                claimed.add(job["id"])
                results[position] = await self._execute(job, handler)

        slots = min(self.batch_size, self.max_concurrent)
        consumers = [asyncio.create_task(consume()) for _ in range(slots)]
        try:
            await asyncio.gather(*consumers)
        finally:
            for task in consumers:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*consumers, return_exceptions=True)
        return [results[position] for position in sorted(results)]

    async def _execute(self, job, handler) -> JobRunResult:
        """为当前协程绑定任务租约，失去处理权时返回数据库中的最新状态。"""
        lease = self.store.processing_lease(job)
        token = current_job_lease.set(lease)
        try:
            return await self._process(job, handler, lease)
        except (JobLeaseLostError, DeliveryCancelledError) as exc:
            # 任务已交给别的进程或已恢复为草稿，迟到的处理结果只用于诊断。
            status = self.store.get_job(lease.job_id)["status"]
            return JobRunResult(lease.job_id, JobStatus(status), str(exc))
        finally:
            current_job_lease.reset(token)

    async def _process(self, job, handler, lease: JobLease) -> JobRunResult:
        """校验并解析原件，跳过过期邮件，按处理结果完成任务或登记失败。"""
        job_id = lease.job_id
        try:
            raw = self.spool.read(job["raw_path"])
            # 解析前核对收件时记录的摘要，避免对损坏或错配的邮件生成回复。
            if hashlib.sha256(raw).hexdigest() != job["raw_sha256"]:
                raise ValueError("原始邮件校验失败")
            message = self.parse_raw_email(raw)
            message.imap_uid = str(job["imap_uid"])
            # INTERNALDATE 代表邮箱收到该邮件的时间，优先于发件人填写的 Date。
            if job["received_at"]:
                message.received_at = job["received_at"]
            # 先应用当前邮箱的规则，避免过期策略给过滤件同步已读标记。
            reason = (
                filter_reason(self.store.db.conn, message)
                if isinstance(message, ParsedEmail)
                else ""
            )
            if reason:
                target = JobStatus.SKIPPED_PROMOTION
            elif self._is_stale(message):
                target = JobStatus.SKIPPED_STALE
            else:
                self.store.assert_processing_lease(job_id)
                target = await self._handle_with_renewal(handler, message, lease)
            # 投递阶段由投递账本负责，处理线程只结束仍归自己所有的 processing 任务。
            current = self.store.get_job(job_id)["status"]
            if current == JobStatus.PROCESSING.value:
                current = self.store.complete_job(
                    job_id,
                    target,
                    actor=self.worker_id,
                    filtered_message=message if reason else None,
                    filter_code=reason,
                )["status"]
            return JobRunResult(job_id, JobStatus(current))
        except (JobLeaseLostError, DeliveryCancelledError):
            raise
        except Exception as exc:
            status = JobStatus(self.store.get_job(job_id)["status"])
            if status in {JobStatus.PROCESSING, JobStatus.SEND_PREPARED}:
                status = self.store.fail_job(
                    job_id, str(exc), self.max_attempts, self.retry_delays, actor=self.worker_id
                )
            return JobRunResult(job_id, status, str(exc))

    async def _handle_with_renewal(self, handler, message, lease: JobLease) -> JobStatus:
        """等待业务处理期间周期性续租，失去租约时取消未完成的处理。"""
        work = asyncio.create_task(handler(message, lease.job_id))
        try:
            while not work.done():
                done, _ = await asyncio.wait({work}, timeout=self.lease_seconds / 3)
                if done:
                    break
                renewed = await asyncio.to_thread(
                    self.store.renew_processing_lease,
                    lease.job_id,
                    lease.owner,
                    self.lease_seconds,
                )
                if not renewed:
                    # 进入 SMTP 阶段后已有独立租约，等待投递结果，禁止延长发送超时。
                    status = self.store.get_job(lease.job_id)["status"]
                    if status in {JobStatus.PROCESSING.value, JobStatus.RETRY_WAIT.value}:
                        raise JobLeaseLostError("当前任务续租失败，停止本轮处理")
                    break
            return await work
        finally:
            if not work.done():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
