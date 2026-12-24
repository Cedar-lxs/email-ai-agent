"""使用独立临时库验证旧邮件的筛选范围，保留原始记录和人工处理历史。"""

import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.case_search import CaseSearch
from email_agent.application.quality_report import quality_report
from email_agent.application.support_analytics import SupportAnalytics
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.ticket_store import TicketStore


class HistoricalMailScopeTests(unittest.TestCase):
    customer = "customer@example.org"
    invitation = "展会邀请函：诚邀您莅临深圳国际电子展"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "history.db"
        self.db = EmailDB(str(self.path))
        self.addCleanup(self.db.conn.close)
        self.store = TicketStore(self.db)
        for key, sender, subject, body in (
            ("support", self.customer, "PoE camera", "I contacted you on Facebook. No power."),
            ("social", "notify@facebookmail.com", "PoE group activity", "New post in your group."),
            ("promo", self.customer, self.invitation, "Visit our PoE booth at the trade show."),
        ):
            self.db.mark_processed(key, subject, sender, status="escalated", original_body=body)
            self.db.save_decision_trace(key, {"action": "escalated"})
            self.db.save_conversation(sender, key, "customer", body)

    def test_mail_and_customer_history_filter_before_pagination_without_deletion(self):
        for query in ("", "PoE"):
            with self.subTest(query=query):
                self.assertEqual(self.db.count_emails(query=query), 1)
                rows = self.db.get_emails(query=query, limit=1)
                self.assertEqual([row["message_id"] for row in rows], ["support"])
                self.assertEqual(self.db.get_emails(query=query, limit=1, offset=1), [])
        self.assertEqual(self.db.get_status_counts(), {"escalated": 1})
        self.assertEqual(self.db.get_today_ticket_stats()["total"], 1)
        self.assertEqual(self.db.count_customer_tickets(self.customer), 1)
        for load in (self.db.get_customer_history, self.db.get_history_for_sender):
            rows = load(self.customer, limit=1)
            self.assertEqual([row["message_id"] for row in rows], ["support"])
        self.assertEqual(self.db.get_email("promo")["subject"], self.invitation)

    def test_non_text_legacy_body_does_not_break_the_entire_mail_list(self):
        with self.db.conn as conn:
            conn.execute("UPDATE processed_emails SET original_body=?", (b"legacy",))
        self.assertEqual(self.db.count_emails(), 1)

    def test_excluded_parent_is_not_used_to_generate_a_new_reply(self):
        MailJobStore(self.db)
        message = SimpleNamespace(message_id="new", sender=self.customer, in_reply_to="promo")
        self.assertEqual(self.db.get_reply_history(message), [])
        message.in_reply_to = "support"
        self.assertIn("No power", self.db.get_reply_history(message)[0]["content"])

    def test_excluded_mail_is_neither_a_case_nor_a_source_query(self):
        for key in ("support", "promo", "social"):
            self.db.update_status(key, "replied")
            sender = self.db.get_email(key)["sender"]
            self.db.save_conversation(sender, key, "agent", "Check the power supply.")
        search = CaseSearch(self.db).search
        result = search(query="PoE")
        self.assertEqual(result["pool_size"], 1)
        self.assertEqual([case["message_id"] for case in result["cases"]], ["support"])
        for key in ("social", "promo"):
            self.assertEqual(search(message_id=key, query="PoE")["cases"], [])

    def test_analytics_and_standalone_quality_report_use_the_same_scope(self):
        stats = SupportAnalytics(self.db).summary()
        self.assertEqual(stats["excluded"], 2)
        self.assertEqual(sum(row["count"] for row in stats["rows"]), 1)
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as conn:
            report = quality_report(conn, {})
        self.assertEqual(report["sample_size"], 1)
        self.assertEqual(report["actions"], {"escalated": 1})

    def test_filter_hides_untouched_adverts_but_keeps_claimed_work_accessible(self):
        # 模拟规则上线前已被客服认领、随后匹配到新规则的旧记录。
        self.db.mark_processed("active", "Follow-up", self.customer, status="escalated")
        self.store.update_ticket("active", action="claim", actor="support", version=0)
        with self.db.conn as conn:
            conn.execute(
                "UPDATE processed_emails SET subject=? WHERE message_id='active'",
                (self.invitation,),
            )
        result = self.store.list_tickets()
        self.assertEqual({row["message_id"] for row in result["tickets"]}, {"support", "active"})
        self.assertEqual(result["counts"]["unassigned"], 1)
        self.assertEqual(result["counts"]["in_progress"], 1)
        ticket = self.store.update_ticket(
            "active", action="note", actor="support", version=1, note="Checked"
        )
        self.assertEqual(ticket["version"], 2)
