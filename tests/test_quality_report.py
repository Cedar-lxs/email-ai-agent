"""验证质量统计的时间范围、证据口径和隐私边界。"""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.quality_report import quality_report
from email_agent.cli import main
from email_agent.infrastructure.database import EmailDB


class QualityReportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.db"
        self.db = EmailDB(str(self.path))
        self.addCleanup(self.db.conn.close)
        self.today = date(2026, 12, 18)
        self.config = {
            "database": {"path": str(self.path)},
            "workflow": {"auto_reply_types": ["网络连接"]},
        }

    def insert(self, key, trace, stamp="2026-12-18 00:00:00"):
        content = trace if isinstance(trace, str) else json.dumps(trace, ensure_ascii=False)
        with self.db.conn as conn:
            conn.execute(
                """INSERT INTO processed_emails
                 (message_id,status,subject,sender,decision_trace,first_processed_at)
                 VALUES (?,'escalated','私人主题','private@example.org',?,?)""",
                (key, content, stamp),
            )

    def test_only_explicit_missing_evidence_is_a_gap(self):
        self.insert(
            "1",
            {
                "action": "escalated",
                "intent": "网络连接",
                "blocking_reasons": ["missing_knowledge"] * 2,
            },
            "2026-12-12 00:00:00",
        )
        self.insert(
            "2",
            {
                "action": "escalated",
                "intent": "private@example.org",
                "blocking_reasons": ["business_or_high_risk", "私人主题"],
            },
        )
        self.insert(
            "3",
            {
                "action": "draft_ready",
                "intent": "网络连接",
                "blocking_reasons": ["product_conflict"],
                "used_web_search": True,
            },
        )
        self.insert(
            "4",
            {
                "action": "escalated",
                "intent": "private@example.org",
                "blocking_reasons": ["missing_knowledge"],
            },
        )
        self.insert("5", {"action": "skipped_self"})
        self.insert("6", {"action": "draft_ready"}, "2026-12-11 23:59:59")
        self.insert("7", {"action": "draft_ready"}, "2026-12-19 00:00:00")
        self.insert("8", {}, None)
        self.db.conn.execute("PRAGMA query_only=ON")
        report = quality_report(self.db.conn, self.config, days=7, today=self.today)
        self.assertEqual(report["sample_size"], 4)
        self.assertEqual(report["actions"], {"escalated": 3, "draft_ready": 1})
        self.assertEqual(report["knowledge_gaps"], {"网络连接": 1, "未分类": 1})
        self.assertEqual(report["reasons"]["missing_knowledge"], 2)
        self.assertEqual(report["reasons"]["product_conflict"], 1)
        self.assertEqual(report["web_search"], 1)
        self.assertEqual(report["unknown_time"], 1)
        self.assertNotIn("private", str(report))
        self.assertNotIn("私人主题", str(report))

    def test_invalid_trace_and_empty_data_are_not_successes(self):
        self.assertEqual(
            quality_report(self.db.conn, self.config, days=1, today=self.today)["sample_size"], 0
        )
        for i, trace in enumerate(
            ["invalid", [], {"action": []}, {"action": "private@example.org"}]
        ):
            self.insert(str(i), trace)
        report = quality_report(self.db.conn, self.config, days=1, today=self.today)
        self.assertEqual(report["unclassified"], 4)
        self.assertEqual(report["actions"], {})
        self.assertNotIn("private", str(report))

    def test_cli_never_starts_poll_or_outputs_customer_info(self):
        with (
            patch("email_agent.cli.EmailAgent") as agent,
            patch("email_agent.cli.load_config", return_value=self.config),
        ):
            for args in (
                ["quality-report", "0"],
                ["quality-report", "366"],
                ["quality-report", "x"],
                ["quality-report", "7", "extra"],
            ):
                self.assertNotEqual(main(args), 0)
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["quality-report", "7"]), 0)
            self.assertIn("knowledge_gaps", json.loads(output.getvalue()))
            agent.assert_not_called()
