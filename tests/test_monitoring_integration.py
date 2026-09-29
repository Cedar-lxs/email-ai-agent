import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.email_service import EmailAgent
from email_agent.application.knowledge_service import KnowledgeService
from email_agent.domain.models import MultimodalObservation
from email_agent.infrastructure.knowledge.lexical import LexicalKnowledgeRetriever


class FakeHealthReporter:
    def __init__(self):
        self.calls = []

    def success(self, component, operation, **kwargs):
        self.calls.append(("success", component, operation, kwargs))

    def failure(self, component, operation, exc, **kwargs):
        self.calls.append(("failure", component, operation, kwargs, exc.__class__.__name__))
        return SimpleNamespace(code="safe_failure")


class Upload:
    filename = "base.md"

    def save(self, target):
        Path(target).write_text("# GS105\nTroubleshooting", encoding="utf-8")


class MonitoringIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_async_retry_reports_one_final_success_after_retries(self):
        agent = object.__new__(EmailAgent)
        agent.config = {"ai": {"provider": "deepseek"}}
        agent.health_reporter = FakeHealthReporter()
        attempts = 0

        async def operation():
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise RuntimeError("temporary customer content must not be stored")
            return "ok"

        with patch("email_agent.application.email_service.asyncio.sleep", new=AsyncMock()):
            result = await agent._retry_async(
                operation, "AI 意图分析", health_operation="intent"
            )

        self.assertEqual(result, "ok")
        self.assertEqual(attempts, 3)
        self.assertEqual(len(agent.health_reporter.calls), 1)
        self.assertEqual(agent.health_reporter.calls[0][:3], ("success", "llm", "intent"))

    def test_sync_retry_reports_one_final_failure_and_preserves_cause(self):
        agent = object.__new__(EmailAgent)
        agent.config = {"ai": {"provider": "deepseek"}}
        agent.health_reporter = FakeHealthReporter()

        with patch("email_agent.application.email_service.time.sleep"):
            with self.assertRaises(RuntimeError) as raised:
                agent._retry(
                    lambda: (_ for _ in ()).throw(ValueError("private body")),
                    "AI 回复生成", attempts=2, health_operation="reply",
                )

        self.assertIsInstance(raised.exception.__cause__, ValueError)
        self.assertEqual(len(agent.health_reporter.calls), 1)
        self.assertEqual(agent.health_reporter.calls[0][:3], ("failure", "llm", "reply"))
        self.assertNotIn("private body", str(agent.health_reporter.calls[0]))

    async def test_mail_poll_reports_success_and_heartbeat(self):
        fetcher = SimpleNamespace(
            connect_async=AsyncMock(), disconnect_async=AsyncMock()
        )
        agent = object.__new__(EmailAgent)
        agent.logger = Mock()
        agent.health_reporter = FakeHealthReporter()
        agent.monitoring_store = Mock()
        agent.mail_jobs = Mock()
        agent.mail_jobs.jobs_ready_to_mark_seen.return_value = []
        agent.ingestion = Mock()
        agent.ingestion.ingest.return_value = SimpleNamespace(
            uid_validity="7", scanned_uids=[], discovered_job_ids=[]
        )
        agent.worker = SimpleNamespace(run_available=AsyncMock(return_value=[]))
        agent._cleanup_expired_spool = Mock()
        agent.process_job_email_async = AsyncMock()
        agent._fetcher = Mock(return_value=fetcher)

        await agent.run_once_async()

        self.assertEqual(agent.health_reporter.calls[0][:3], ("success", "imap", "ingest"))
        agent.monitoring_store.start_heartbeat.assert_called_once_with("mail_poll")
        agent.monitoring_store.finish_heartbeat.assert_called_once_with(
            "mail_poll", success=True, error_code=""
        )

    async def test_imap_failure_is_reported_but_local_jobs_still_run(self):
        fetcher = SimpleNamespace(
            connect_async=AsyncMock(side_effect=ConnectionError("mail secret")),
            disconnect_async=AsyncMock(),
        )
        agent = object.__new__(EmailAgent)
        agent.logger = Mock()
        agent.health_reporter = FakeHealthReporter()
        agent.monitoring_store = Mock()
        agent.mail_jobs = Mock()
        agent.mail_jobs.jobs_ready_to_mark_seen.return_value = []
        agent.worker = SimpleNamespace(run_available=AsyncMock(return_value=["local-job"]))
        agent._cleanup_expired_spool = Mock()
        agent.process_job_email_async = AsyncMock()
        agent._fetcher = Mock(return_value=fetcher)

        result = await agent.run_once_async()

        self.assertEqual(result, ["local-job"])
        self.assertEqual(agent.health_reporter.calls[0][:3], ("failure", "imap", "ingest"))
        agent.monitoring_store.finish_heartbeat.assert_called_once_with(
            "mail_poll", success=False, error_code="safe_failure"
        )

    async def test_heartbeat_storage_failure_does_not_stop_mail_processing(self):
        fetcher = SimpleNamespace(
            connect_async=AsyncMock(), disconnect_async=AsyncMock()
        )
        broken_store = SimpleNamespace(
            start_heartbeat=Mock(side_effect=RuntimeError("database unavailable")),
            finish_heartbeat=Mock(side_effect=RuntimeError("database unavailable")),
        )
        agent = object.__new__(EmailAgent)
        agent.logger = Mock()
        agent.health_reporter = FakeHealthReporter()
        agent.monitoring_store = broken_store
        agent.mail_jobs = Mock()
        agent.mail_jobs.jobs_ready_to_mark_seen.return_value = []
        agent.ingestion = Mock()
        agent.ingestion.ingest.return_value = SimpleNamespace(
            uid_validity="7", scanned_uids=[], discovered_job_ids=[]
        )
        agent.worker = SimpleNamespace(run_available=AsyncMock(return_value=["processed"]))
        agent._cleanup_expired_spool = Mock()
        agent.process_job_email_async = AsyncMock()
        agent._fetcher = Mock(return_value=fetcher)

        result = await agent.run_once_async()

        self.assertEqual(result, ["processed"])
        broken_store.start_heartbeat.assert_called_once()
        broken_store.finish_heartbeat.assert_called_once()

    async def test_multimodal_reports_only_final_observation_without_diagnostics(self):
        agent = object.__new__(EmailAgent)
        agent.config = {
            "multimodal": {"enabled": True, "provider": "deepseek"}
        }
        agent.health_reporter = FakeHealthReporter()
        agent.media_storage = SimpleNamespace(
            save=Mock(return_value=([SimpleNamespace()], [])),
            manifest=Mock(return_value=[]),
        )
        observation = MultimodalObservation(
            errors=["customer image OCR raw failure"],
            diagnostics={"raw": "private image text"},
        )
        agent.multimodal_analyzer = SimpleNamespace(
            analyze_async=AsyncMock(return_value=observation)
        )
        agent.db = SimpleNamespace(
            save_media_manifest=Mock(), save_multimodal_trace=Mock()
        )
        email = SimpleNamespace(
            message_id="m1", subject="private subject", body_text="private body",
            media=[SimpleNamespace()],
        )

        await agent._prepare_multimodal_async(email)

        self.assertEqual(len(agent.health_reporter.calls), 1)
        self.assertEqual(
            agent.health_reporter.calls[0][:3], ("failure", "multimodal", "analysis")
        )
        self.assertNotIn("private", str(agent.health_reporter.calls[0]))

    def test_knowledge_rebuild_reports_one_final_outcome(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            (directory / "base.md").write_text("# GS105\nTroubleshooting", encoding="utf-8")
            reporter = FakeHealthReporter()
            retriever = LexicalKnowledgeRetriever(directory)
            service = KnowledgeService(directory, retriever, health_reporter=reporter)

            result = service.rebuild()

            self.assertGreaterEqual(result.entries, 1)
            self.assertEqual(len(reporter.calls), 1)
            self.assertEqual(reporter.calls[0][:3], ("success", "knowledge", "rebuild"))

    def test_failed_knowledge_upload_rollback_is_not_reported_twice(self):
        with tempfile.TemporaryDirectory() as root:
            reporter = FakeHealthReporter()

            class Retriever:
                entries = []

                def __init__(self):
                    self.calls = 0

                def rebuild(self):
                    self.calls += 1
                    if self.calls == 1:
                        raise RuntimeError("index failed")
                    return SimpleNamespace(errors=[])

            retriever = Retriever()
            service = KnowledgeService(
                Path(root), retriever, health_reporter=reporter
            )

            with self.assertRaises(RuntimeError):
                service.upload([Upload()])

            self.assertEqual(retriever.calls, 2)
            self.assertEqual(len(reporter.calls), 1)
            self.assertEqual(reporter.calls[0][:3], ("failure", "knowledge", "rebuild"))


if __name__ == "__main__":
    unittest.main()
