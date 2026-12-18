"""用独立连接模拟旧进程迟到、任务重新领取和慢请求续租。"""

import asyncio
import hashlib
import sys
import tempfile
import unittest
from contextvars import Context
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.delivery_service import DeliveryService
from email_agent.application.mail_worker import MailJobWorker
from email_agent.domain.mail_jobs import JobLeaseLostError, JobStatus, current_job_lease
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.mail_job_store import MailJobStore


class ProcessingLeaseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = EmailDB(str(Path(temp.name) / "jobs.db"))
        self.addCleanup(self.db.conn.close)
        self.now = datetime(2026, 1, 12, 12)
        self.store = MailJobStore(self.db, clock=lambda: self.now)
        self.other = MailJobStore(self.db, clock=lambda: self.now)
        self.sender = Mock(account="service@example.test")
        self.delivery = DeliveryService(self.store, self.sender)
        self.worker = MailJobWorker(
            self.store,
            SimpleNamespace(read=lambda _: b"mail"),
            parse_raw_email=lambda _: SimpleNamespace(),
            batch_size=3,
            max_concurrent=1,
            lease_seconds=10,
            worker_id="worker-a",
            clock=lambda: self.now,
        )

    def discover(self, uid=1):
        self.store.record_discovery(
            job_id=f"job-{uid}",
            account="service@example.test",
            folder="INBOX",
            uid_validity="1",
            imap_uid=uid,
            message_id=f"m{uid}@example.test",
            raw_path="unused",
            raw_sha256=hashlib.sha256(b"mail").hexdigest(),
        )

    def reclaim(self, worker_id="worker-b"):
        self.now += timedelta(seconds=11)
        self.other.recover_expired()
        self.now += timedelta(seconds=60)
        return self.other.claim_next(worker_id, 10)

    def prepare(self):
        return self.delivery.prepare_reply(
            job_id="job-1",
            business_message_id="m1@example.test",
            recipient="customer@example.test",
            subject="Test",
            body="Old reply",
            in_reply_to="m1@example.test",
            created_by="auto",
        )

    async def test_waiting_messages_keep_their_entire_lease_until_a_slot_is_free(self):
        for uid in range(1, 5):
            self.discover(uid)
        initial_states = []

        async def process(message, job_id):
            if job_id == "job-1":
                initial_states.extend(self.other.get_job(f"job-{i}") for i in range(2, 5))
            self.now += timedelta(seconds=8)
            return JobStatus.DRAFT_READY

        results = await self.worker.run_available(process)
        self.assertEqual([row["status"] for row in initial_states], ["pending"] * 3)
        self.assertEqual([row["attempt_count"] for row in initial_states], [0, 0, 0])
        self.assertEqual([result.job_id for result in results], ["job-1", "job-2", "job-3"])
        self.assertEqual([result.status for result in results], [JobStatus.DRAFT_READY] * 3)
        self.assertEqual(self.store.get_job("job-4")["status"], "pending")

    async def test_delayed_success_cannot_complete_a_reclaimed_job(self):
        self.discover()

        async def process(message, job_id):
            self.reclaim()
            return JobStatus.DRAFT_READY

        result = (await self.worker.run_available(process))[0]
        self.assertEqual(result.status, JobStatus.PROCESSING)
        self.assertEqual(self.store.get_job("job-1")["lease_owner"], "worker-b")

    async def test_simultaneous_handlers_keep_separate_claims(self):
        self.discover(1)
        self.discover(2)
        self.worker.max_concurrent = 2
        active = {}
        ready = asyncio.Event()

        async def process(message, job_id):
            lease = current_job_lease.get()
            active[job_id] = lease
            if len(active) == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), timeout=2)
            lease.assert_processing(self.db.conn)
            other_job = "job-2" if job_id == "job-1" else "job-1"
            with self.assertRaises(JobLeaseLostError):
                self.store.assert_processing_lease(other_job)
            return JobStatus.DRAFT_READY

        results = await self.worker.run_available(process)
        self.assertEqual([r.status for r in results], [JobStatus.DRAFT_READY] * 2)
        self.assertNotEqual(active["job-1"].owner, active["job-2"].owner)
        self.assertIsNone(current_job_lease.get())

    async def test_delayed_failure_cannot_requeue_even_when_worker_names_match(self):
        self.discover()

        async def process(message, job_id):
            self.reclaim("worker-a")
            raise RuntimeError("late response")

        result = (await self.worker.run_available(process))[0]
        self.assertEqual(result.status, JobStatus.PROCESSING)
        self.assertEqual(self.store.get_events("job-1")[-1]["event_type"], "claimed")

    async def test_delayed_handler_cannot_prepare_a_reply_from_a_thread(self):
        self.discover()

        async def process(message, job_id):
            self.reclaim()
            await asyncio.to_thread(self.prepare)
            return JobStatus.DRAFT_READY

        await self.worker.run_available(process)
        self.assertIsNone(self.store.get_active_delivery_for_message("m1@example.test"))
        self.assertEqual(self.store.get_job("job-1")["status"], "processing")

    async def test_lease_expiring_before_recovery_stops_processing_and_draft_writes(self):
        self.discover()
        writes = []

        async def process(message, job_id):
            self.now += timedelta(seconds=10)
            self.store.assert_processing_lease(job_id)
            writes.append(job_id)
            return JobStatus.DRAFT_READY

        result = (await self.worker.run_available(process))[0]
        self.assertEqual(writes, [])
        self.assertEqual(result.status, JobStatus.PROCESSING)
        self.assertEqual(self.other.recover_expired(), ["job-1"])

    async def test_failure_after_another_worker_finished_keeps_the_new_result(self):
        self.discover()

        async def process(message, job_id):
            self.reclaim()
            # 模拟另一个进程提交，不能让它继承当前协程持有的旧凭证。
            Context().run(self.other.complete_job, job_id, JobStatus.ESCALATED, actor="worker-b")
            raise RuntimeError("old handler failed")

        result = (await self.worker.run_available(process))[0]
        self.assertEqual(result.status, JobStatus.ESCALATED)
        self.assertEqual(self.store.get_events("job-1")[-1]["actor"], "worker-b")

    async def test_long_await_renews_the_live_lease(self):
        self.discover()
        self.worker.lease_seconds = 1
        deadlines = []

        async def process(message, job_id):
            deadlines.append(self.other.get_job(job_id)["lease_expires_at"])
            self.now += timedelta(milliseconds=600)
            await asyncio.sleep(0.7)
            deadlines.append(self.other.get_job(job_id)["lease_expires_at"])
            self.now += timedelta(milliseconds=600)
            self.other.recover_expired()
            return JobStatus.DRAFT_READY

        result = (await self.worker.run_available(process))[0]
        self.assertGreater(deadlines[1], deadlines[0])
        self.assertEqual(result.status, JobStatus.DRAFT_READY)
        self.assertIsNone(self.store.get_job("job-1")["lease_expires_at"])

    def test_old_owner_cannot_renew_complete_or_fail_another_claim(self):
        self.discover()
        self.store.claim_next("worker-a", 10)
        self.reclaim()
        with self.assertRaises(ValueError):
            self.store.complete_job("job-1", JobStatus.DRAFT_READY, actor="worker-a")
        with self.assertRaises(ValueError):
            self.store.fail_job("job-1", "late", 3, [60], actor="worker-a")
        self.assertFalse(self.store.renew_processing_lease("job-1", "worker-a", 60))
        self.assertEqual(self.store.get_job("job-1")["lease_owner"], "worker-b")

    def test_expired_owner_cannot_renew_complete_retry_or_prepare(self):
        self.discover()
        self.store.claim_next("worker-a", 10)
        self.now += timedelta(seconds=10)
        with self.assertRaises(ValueError):
            self.prepare()
        with self.assertRaises(ValueError):
            self.store.complete_job("job-1", JobStatus.DRAFT_READY, actor="worker-a")
        with self.assertRaises(ValueError):
            self.store.fail_job("job-1", "late", 3, [60], actor="worker-a")
        self.assertFalse(self.store.renew_processing_lease("job-1", "worker-a", 60))

    def test_omitting_actor_cannot_complete_or_requeue_another_claim(self):
        self.discover()
        self.other.claim_next("worker-b", 10)
        with self.assertRaises(JobLeaseLostError):
            self.store.complete_job("job-1", JobStatus.DRAFT_READY)
        with self.assertRaises(JobLeaseLostError):
            self.store.fail_job("job-1", "late", 3, [60])

    async def test_preparation_error_does_not_overwrite_the_delivery_lease(self):
        self.discover()

        async def process(message, job_id):
            self.prepare()
            raise RuntimeError("interrupted before SMTP")

        result = (await self.worker.run_available(process))[0]
        self.assertEqual(result.status, JobStatus.SEND_PREPARED)
        self.now += timedelta(seconds=601)
        self.assertEqual(self.store.recover_expired(), ["job-1"])
        self.assertEqual(self.store.get_job("job-1")["status"], "dead_letter")

    async def test_confirmed_safe_failure_remains_retryable_by_the_current_worker(self):
        self.discover()

        async def process(message, job_id):
            self.store.fail_delivery_safely(self.prepare(), "login failed")
            raise RuntimeError("login failed")

        result = (await self.worker.run_available(process))[0]
        self.assertEqual(result.status, JobStatus.RETRY_WAIT)

    def test_processing_heartbeat_never_extends_preparation_timeout(self):
        self.discover()
        self.store.claim_next("worker-a", 10)
        delivery_id = self.prepare()
        self.now += timedelta(seconds=5)
        self.assertFalse(self.store.renew_processing_lease("job-1", "worker-a", 900))
        self.now += timedelta(seconds=595)
        self.assertEqual(self.store.recover_expired(), ["job-1"])
        self.assertEqual(self.store.get_delivery(delivery_id)["status"], "cancelled")

    async def test_retry_due_within_the_same_batch_is_not_claimed_twice(self):
        self.discover()
        self.worker.retry_delays = (0,)

        async def process(message, job_id):
            raise RuntimeError("retry now")

        results = await self.worker.run_available(process)
        self.assertEqual(len(results), 1)
        self.assertEqual(self.store.get_job("job-1")["attempt_count"], 1)
