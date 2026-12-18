"""只在临时数据库和模拟通道上验证钉钉的启用时机、内容和去重。"""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.monitoring_service import MonitoringService
from email_agent.domain.monitoring import RuleEvaluation
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.dingtalk import DingTalkResult
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.monitoring_store import MonitoringStore


class DingTalkActivationTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.db = EmailDB(str(Path(root.name) / "mail.db"))
        self.addCleanup(self.db.conn.close)
        self.store = MonitoringStore(self.db)
        self.jobs = MailJobStore(self.db)
        self.notifier = Mock(configured=True)
        accepted = DingTalkResult(True, 200, "", "已接收")
        self.notifier.send_once.return_value = accepted
        self.notifier.send.return_value = accepted
        engine = Mock(evaluate_and_persist=Mock(return_value=[]))
        self.service = MonitoringService(engine, self.store, self.notifier)

    def receive(self, uid, status):
        message = f"<private-{uid}@example.org>"
        self.jobs.record_discovery(
            job_id=f"j-{uid}",
            account="agent@example.org",
            folder="INBOX",
            uid_validity="1",
            imap_uid=uid,
            message_id=message,
            raw_path="unused",
            raw_sha256="unused",
        )
        self.db.mark_processed(message, "客户内部信息", "customer@example.org", status=status)
        with self.db.conn as conn:
            conn.execute("UPDATE mail_jobs SET status=? WHERE message_id=?", (status, message))

    def test_explicit_activation_only_after_one_accepted_test(self):
        self.receive(1, "draft_ready")
        self.store.apply_evaluation(
            RuleEvaluation("old", True, "warning", "历史告警", "", {}, {}), 1, 60
        )
        self.assertFalse(self.service.summary()["dingtalk"]["mail_notifications_enabled"])
        self.notifier.send_once.side_effect = lambda _: DingTalkResult(
            not self.store.mail_notifications_enabled(), 200, "", "已接收"
        )
        result = self.service.send_test_notification(enable_mail=True)
        self.assertTrue(result["ok"])
        self.assertTrue(self.service.summary()["dingtalk"]["mail_notifications_enabled"])
        self.assertTrue(self.service.send_test_notification(enable_mail=True)["ok"])
        self.notifier.send_once.assert_called_once()
        test = self.notifier.send_once.call_args.args[0]["text"]
        self.assertIn("AI 邮件助手", test)
        self.assertNotIn("http", test)
        self.assertEqual(self.service.run_once()["sent"], 0)
        self.receive(2, "draft_ready")
        self.receive(3, "escalated")
        self.assertEqual(self.service.run_once()["sent"], 1)
        self.assertEqual(self.service.run_once()["sent"], 0)
        self.notifier.send.assert_called_once()
        message = self.notifier.send.call_args.args[0]
        for phrase in ("新邮件 2 封", "待审核 1 封", "转人工 1 封"):
            self.assertIn(phrase, message["text"])
        for phrase in ("example.org", "客户内部信息", "http"):
            self.assertNotIn(phrase, str(message))

    def test_failed_test_cannot_enable_or_retry_even_in_a_later_monitor_run(self):
        self.notifier.send_once.return_value = DingTalkResult(False, None, "timeout", "超时")
        self.assertFalse(self.service.send_test_notification(enable_mail=True)["ok"])
        self.assertFalse(self.store.mail_notifications_enabled())
        row = self.db.conn.execute(
            "SELECT status, next_attempt_at FROM alert_notifications"
        ).fetchone()
        self.assertEqual(tuple(row), ("failed", None))
        self.store.queue_test_notification({"title": "上次中断的测试"})
        self.receive(1, "escalated")
        self.assertEqual(self.service.run_once()["claimed"], 0)
        self.notifier.send.assert_not_called()
        self.notifier.send_once.assert_called_once()

    def test_ordinary_channel_test_keeps_subscription_unchanged(self):
        self.assertTrue(self.service.send_test_notification()["ok"])
        self.assertFalse(self.store.mail_notifications_enabled())

    def test_mail_template_ignores_unknown_fields_and_non_numeric_content(self):
        unsafe = "customer@example.org"
        item = SimpleNamespace(
            kind="mail_activity",
            payload={
                "title": unsafe,
                "summary": unsafe,
                "new_count": unsafe,
                "draft_count": 1,
                "escalated_count": -2,
            },
        )
        message = self.service._message(item)
        self.assertNotIn(unsafe, str(message))
        self.assertNotIn("-2", str(message))
        self.assertIn("待审核 1 封", message["text"])

    def test_collection_failure_still_delivers_health_alerts(self):
        self.store.enable_mail_notifications()
        self.store.apply_evaluation(
            RuleEvaluation("new", True, "warning", "告警", "", {}, {}), 1, 60
        )
        self.store.collect_mail_notifications = Mock(side_effect=RuntimeError("private"))
        result = self.service.run_once()
        self.assertEqual(result["sent"], 1)
        self.assertFalse(result["ok"])
        self.assertNotIn("private", str(result))
        self.assertEqual(self.store.get_heartbeat("monitor")["last_status"], "failure")

    def test_overdue_reminder_contains_only_the_count(self):
        item = SimpleNamespace(
            kind="mail_activity",
            created_at="2026-12-18 09:07:00.000000",
            payload={
                "overdue_count": 2,
                "assignee": "private-name",
                "note": "private-note",
            },
        )
        message = self.service._message(item)
        self.assertIn("跟进超时 2 封", message["text"])
        self.assertIn("2026-12-18 09:07", message["text"])
        self.assertNotIn("private", str(message))
