"""统计结果以邮件去重，不向工作台的汇总接口输出客户信息。"""

import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.support_analytics import SupportAnalytics
from email_agent.domain.support_types import TECHNICAL_TYPES, normalize_intent
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.web.app import create_app


class SupportAnalyticsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = EmailDB(str(Path(directory.name) / "app.db"))
        self.addCleanup(self.db.conn.close)
        self.jobs = MailJobStore(self.db)
        self.stats = SupportAnalytics(self.db, clock=lambda: datetime(2026, 12, 18, 11, 0))

    def insert(
        self,
        key,
        intent,
        state="draft_ready",
        sender="private@example.org",
        date="2026-11-17 09:00:00",
    ):
        self.db.mark_processed(
            key, "Private title", sender, intent=intent, status=state, original_body="Private body"
        )
        with self.db.conn as conn:
            conn.execute(
                "UPDATE processed_emails SET received_at=?, first_processed_at=? WHERE message_id=?",
                (date, "2026-12-11 10:00:00", key),
            )

    def test_groups_are_exhaustive_and_no_untrusted_text_is_returned(self):
        self.assertEqual(normalize_intent("  故障 "), "故障排查")
        self.assertEqual(normalize_intent(None), "未分类")
        self.assertEqual(normalize_intent("买家姓名"), "未分类")
        self.assertNotIn("其他", TECHNICAL_TYPES)
        self.insert("ticket-1", "故障排查", "escalated")
        self.insert("ticket-2", "故障", "escalated")
        self.insert("ticket-3", "业务问题", "replied")
        self.insert("ticket-4", "私人自由文本", "rejected")
        self.insert("ticket-5", "其他")
        self.insert("ticket-6", "其他技术问题")
        self.insert("ticket-7", "网络连接", "skipped_self")
        self.insert("ticket-8", "网络连接", sender="self@example.org")
        self.jobs.bind_mailbox("self@example.org", SimpleNamespace())
        summary = self.stats.summary()
        self.assertEqual(summary["as_of"], "2026-12-18")
        self.assertEqual(summary["excluded"], 2)
        self.assertEqual(len(summary["rows"]), 5)
        self.assertEqual(sum(r["count"] for r in summary["rows"]), 6)
        self.assertEqual(
            sum(r["count"] for r in summary["rows"] if r["type"] in TECHNICAL_TYPES), 3
        )
        self.assertEqual(sum(r["count"] for r in summary["rows"] if r["type"] == "故障排查"), 2)
        raw = json.dumps(summary, ensure_ascii=False)
        for private in ("private@", "Private", "ticket-", "私人自由文本", "example.org"):
            self.assertNotIn(private, raw)

    def test_dates_preserve_unknowns_and_do_not_use_the_time_of_the_report(self):
        self.insert("first", None, date="not a date")
        self.insert("second", "网络连接", date=None)
        with self.db.conn as conn:
            conn.execute(
                "UPDATE processed_emails SET first_processed_at=NULL WHERE message_id='second'"
            )
        summary = self.stats.summary()
        self.assertEqual({r["day"] for r in summary["rows"]}, {"2026-12-11", None})
        self.assertEqual(summary["fallback_dates"], 1)
        self.assertEqual(summary["unknown_dates"], 1)

    def test_empty_mailbox_and_legacy_database_without_jobs(self):
        other = EmailDB(str(Path(self.db.db_path).with_name("legacy.db")))
        self.addCleanup(other.conn.close)
        service = SupportAnalytics(other)
        self.assertEqual(service.summary()["rows"], [])
        other.mark_processed(
            "m1", "hello", "private@example.org", intent="安装配置", status="replied"
        )
        self.assertEqual(service.summary()["rows"][0]["type"], "安装配置")

    def test_analytics_endpoint_requires_login(self):
        app = create_app(agent=SimpleNamespace(db=self.db, mail_jobs=self.jobs), testing=True)
        client = app.test_client()
        self.assertEqual(client.get("/api/support/analytics").status_code, 401)
        password = "TemporaryAdmin!441"
        client.post(
            "/api/auth/setup",
            json={"username": "tester", "password": password, "confirm_password": password},
        )
        response = client.get("/api/support/analytics")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["rows"], [])
        self.assertIn("no-store", response.headers.get("Cache-Control", ""))

    def test_handoff_reasons_are_ranked_once_without_leaking_free_text(self):
        self.insert("private-id", "网络连接", "escalated")
        self.db.save_decision_trace(
            "private-id",
            {"blocking_reasons": ["translation_failed", "missing_knowledge", "private-note"]},
        )
        self.insert("other-id", "故障排查", "escalated")
        self.db.save_decision_trace("other-id", {"blocking_reasons": ["private-note"]})
        report = self.stats.summary()
        self.assertEqual({r["reason"] for r in report["rows"]}, {"翻译失败", "原因未记录"})
        self.assertNotIn("private", str(report))
