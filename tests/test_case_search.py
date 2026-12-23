"""相似案例只读离线检索，不使用生产邮件、外部模型或网络。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.case_search import CaseSearch
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.ticket_store import TicketStore


class CaseSearchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = EmailDB(str(Path(temp.name) / "cases.db"))
        self.addCleanup(self.db.conn.close)
        self.search = CaseSearch(self.db).search

    def mail(
        self,
        key,
        subject="PoE issue",
        body="No power to camera.",
        *,
        status="replied",
        sender="user@example.org",
        intent="故障",
        parent="",
    ):
        self.db.mark_processed(
            key,
            subject,
            sender,
            intent=intent,
            status=status,
            original_body=body,
            in_reply_to=parent,
        )
        if status == "replied":
            self.db.update_status(key, status, draft_text="PRIVATE_DRAFT", notes="PRIVATE_NOTE")

    def delivery(
        self, key, body="Check the power budget.", status="accepted", recipient="user@example.org"
    ):
        with self.db.conn as conn:
            conn.execute(
                """
                INSERT INTO outbound_deliveries
                    (id,business_message_id,email_message_id,recipient,subject,body,body_sha256,status,
                     created_by,created_at,completed_at)
                VALUES (?,?,?,?,?,?,?,?,'worker','2026-03-12 09:00:00','2026-03-12 09:01:00')
            """,
                (f"d-{key}", key, f"<smtp-{key}>", recipient, "reply", body, "hash", status),
            )

    def legacy(self, key, body="Check the existing power supply.", **kwargs):
        self.mail(key, **kwargs)
        self.db.save_conversation("user@example.org", key, "agent", body)

    def test_replied_evidence_wins_over_drafts_and_unconfirmed_history(self):
        MailJobStore(self.db)
        for key in ("A", "B", "C", "D", "E"):
            self.legacy(key, "Unverified answer")
        self.delivery("A")
        self.delivery("B", status="uncertain")
        self.delivery("C", status="failed_safe")
        self.delivery("D", recipient="someone@example.org")
        self.delivery("E", status="sending")
        for status in ("failed", "escalated", "draft_ready", "rejected"):
            self.legacy(status, status=status)
        self.mail("no-proof")
        result = self.search(query="PoE")
        self.assertEqual(result["total"], 1)
        case = result["cases"][0]
        self.assertEqual(
            set(case),
            {
                "message_id",
                "subject",
                "source",
                "intent",
                "problem",
                "solution",
                "score",
                "reasons",
                "closed_at",
            },
        )
        self.assertEqual(case["message_id"], "A")
        self.assertEqual(case["solution"], "Check the power budget.")
        self.assertEqual(case["closed_at"], "2026-03-12 09:01:00")
        self.assertEqual(case["source"], "replied")
        self.assertNotIn("PRIVATE", str(result))
        self.assertNotIn("Unverified", str(result))

    def test_legacy_reply_requires_same_customer_unique_body_and_reply_time(self):
        self.legacy("ok")
        self.legacy("ambiguous")
        self.db.save_conversation("user@example.org", "ambiguous", "agent", "other answer")
        self.legacy("no-time")
        with self.db.conn as conn:
            conn.execute("UPDATE processed_emails SET replied_at=NULL WHERE message_id='no-time'")
        self.legacy("wrong-recipient", sender="other@example.org")
        self.mail("no-agent")
        result = self.search(query="PoE")
        self.assertEqual(result["pool_size"], 1)
        self.assertEqual([c["message_id"] for c in result["cases"]], ["ok"])

    def test_only_latest_resolution_and_no_reopened_ticket(self):
        tickets = TicketStore(self.db)
        self.mail("ticket", status="escalated")

        def action(name, version, text=""):
            tickets.update_ticket(
                "ticket", action=name, actor="manager", version=version, note=text
            )

        action("claim", 0)
        action("note", 1, "Private working note")
        self.assertEqual(self.search(query="poe")["total"], 0)
        action("resolve", 2, "Initial solution")
        action("reopen", 3, "Still fails")
        self.assertEqual(self.search(query="poe")["total"], 0)
        action("resolve", 4, "更换网线后恢复供电")
        action("note", 5, "Resolved internally")
        case = self.search(query="PoE")["cases"][0]
        self.assertEqual(case["solution"], "更换网线后恢复供电")
        self.assertEqual(case["source"], "resolved")
        self.assertTrue(case["closed_at"])

    def test_cross_language_source_and_model_safety(self):
        self.mail(
            "current",
            subject="无法供电",
            body="客户反馈 GS-105 摄像头 PoE 无法供电",
            status="draft_ready",
        )
        self.legacy("target", subject="GS105 PoE", body="Check the power budget.")
        self.legacy("different", subject="GS108", body="Use another injector.")
        self.legacy("wrong-answer", subject="GS105 PoE", body="Install GS108 firmware.")
        self.legacy("generic", subject="Power over Ethernet", body="Test the cable.")
        self.legacy(
            "unrelated",
            subject="GS105",
            body="See configuration guide.",
        )
        with self.db.conn as conn:
            conn.execute(
                "UPDATE processed_emails SET original_body='VLAN setup' WHERE message_id='unrelated'"
            )
        with patch("socket.socket.connect", side_effect=AssertionError("network")):
            result = self.search(message_id="current")
        self.assertEqual([item["message_id"] for item in result["cases"]], ["target", "generic"])
        self.assertGreater(result["cases"][0]["score"], result["cases"][1]["score"])
        self.assertIn("型号", "".join(result["cases"][0]["reasons"]))
        self.assertEqual(self.search(query="GS105 PoE")["total"], 1)
        self.assertEqual(self.search(query="GS-108")["cases"][0]["message_id"], "different")
        self.assertEqual(self.search(message_id="current", query="GS108")["total"], 0)
        self.assertNotIn("wrong-answer", str(self.search(query="PoE")))

    def test_credentials_on_next_line_and_html_quotes_are_redacted(self):
        self.mail("m", subject="VLAN", body="VLAN setup<br>API key:<br>Leak5678")
        self.db.save_conversation(
            "user@example.org",
            "m",
            "agent",
            "Choose the VLAN ID.\nAddress: 2001:db8::1\n<blockquote>QuotedSecret</blockquote>",
        )
        result = self.search(query="VLAN")
        self.assertEqual(result["total"], 1)
        for fragment in ("Leak5678", "2001:db8", "QuotedSecret"):
            self.assertNotIn(fragment, str(result))

    def test_keyword_and_intent_filters_no_padding(self):
        self.legacy("a", subject="VLAN", body="Check trunk mode.")
        self.legacy("b", subject="VLAN", body="Change tag.", intent="网络连接")
        self.legacy("c", subject="Dropped packets", body="Disconnected.")
        self.mail("open", subject="VLAN 丢包", status="escalated")
        result = self.search(query="虚拟局域网", limit=1)
        self.assertEqual(result["total"], 2)
        self.assertEqual(len(result["cases"]), 1)
        self.assertIs(type(result["cases"][0]["score"]), int)
        self.assertTrue(0 < result["cases"][0]["score"] <= 100)
        self.assertEqual(
            self.search(query="VLAN", intent="故障排查")["cases"][0]["intent"], "故障排查"
        )
        self.assertEqual(self.search(query="VLAN", intent="网络连接")["total"], 1)
        self.assertEqual(self.search(message_id="open", query="VLAN")["total"], 2)
        self.assertEqual(self.search(query="丢包")["cases"][0]["message_id"], "c")
        self.assertEqual(self.search(query="完全无关的恐龙化石")["total"], 0)
        self.assertEqual(self.search(query="the switch network")["total"], 0)

    def test_exclude_same_thread_duplicate_and_own_account(self):
        jobs = MailJobStore(self.db)
        jobs.record_discovery(
            job_id="j",
            account="support@example.org",
            folder="INBOX",
            uid_validity="1",
            imap_uid=1,
            message_id="own",
            raw_path="unused",
            raw_sha256="unused",
        )
        self.mail("own", sender="SUPPORT@example.org")
        self.delivery("own", recipient="support@example.org")
        for key, parent in (
            ("first", ""),
            ("child", "<smtp-first>"),
            ("sibling", "smtp-first"),
            ("next", "<child>"),
        ):
            self.mail(key, subject=f"PoE case {key}", parent=parent)
            self.delivery(key)
        for key in ("dup1", "dup2"):
            self.mail(key, subject="PoE spare")
            self.delivery(key)
        result = self.search(message_id="child")
        self.assertEqual(result["total"], 1)
        self.assertIn(result["cases"][0]["message_id"], ("dup1", "dup2"))

    def test_problem_solution_subject_and_reasons_remove_sensitive_content(self):
        self.mail(
            "safe",
            subject="PoE user@example.org +86 139 0000 0000",
            body=(
                "Dear Support,\nPoE disconnected. Visit https://customer.example.org/troubleshoot\n"
                "IP: 192.168.11.32 MAC: aa:bb:cc:00:11:22\n"
                "Password: TOPSECRET\nSN: XYZ123456\nContact: +1-987-555-2222\n"
                "Best regards,\nSensitive Person\nOn Friday a user wrote:\nOld thread"
            ),
        )
        self.db.save_conversation(
            "user@example.org",
            "safe",
            "agent",
            "Hello Emma,\nCheck the cable.\n口令为保密内容。\napi_key=SECRET_TOKEN\n"
            "Technical Support\nJohn Doe\n> Old thread",
        )
        result = self.search(query="PoE")
        item = result["cases"][0]
        self.assertIn("PoE", item["problem"])
        self.assertIn("Check the cable", item["solution"])
        rendered = json.dumps(result, ensure_ascii=False)
        for forbidden in (
            "@example",
            "139",
            "https",
            "192.168",
            "aa:bb",
            "TOPSECRET",
            "XYZ123456",
            "987",
            "Sensitive",
            "Old thread",
            "Emma",
            "保密内容",
            "SECRET_TOKEN",
            "John Doe",
            "Technical Support",
        ):
            self.assertNotIn(forbidden, rendered)

    def test_distinguishes_port_isolation_login_and_catalog_model_from_generic_terms(self):
        for key, title, body in (
            ("port", "Network port", "Port 5 is slow"),
            ("isolate", "Managed switch", "How to set up port isolation?"),
            ("web", "Web interface", "I cannot log in using my credentials."),
            ("spd", "SW-SPD-001", "No power"),
            ("connector", "CAM-CONN-001", "No power"),
        ):
            self.mail(key, subject=title, body=body)
            self.db.save_conversation("user@example.org", key, "agent", "See the manual.")
        for query, expected in (
            ("port isolation", "isolate"),
            ("端口隔离", "isolate"),
            ("无法登录", "web"),
            ("SW-SPD-001", "spd"),
            ("CAM-CONN-001", "connector"),
        ):
            with self.subTest(query=query):
                self.assertEqual(
                    [c["message_id"] for c in self.search(query=query)["cases"]], [expected]
                )

    def test_search_never_scores_a_case_only_by_shared_salutation_or_disclaimer(self):
        self.mail("previous", subject="Question regarding device", body="Please check the cable.")
        self.db.save_conversation("user@example.org", "previous", "agent", "See the manual.")
        self.assertEqual(self.search(query="question regarding warranty")["total"], 0)

    def test_quoted_history_and_signature_cannot_supply_matching_terms(self):
        self.mail(
            "prior", subject="VLAN", body="Does tagging work?\nOn Monday John wrote:\nPoE issue"
        )
        self.db.save_conversation(
            "user@example.org", "prior", "agent", "Choose an access port.\n-- \nPoE team"
        )
        self.assertEqual(self.search(query="PoE")["total"], 0)
        self.assertEqual(self.search(query="VLAN")["total"], 1)

    def test_validation_empty_results_and_missing_source(self):
        self.legacy("A")
        self.assertEqual(self.search()["cases"], [])
        self.assertEqual(self.search(query="  ")["pool_size"], 1)
        with self.assertRaises(LookupError):
            self.search(message_id="missing")
        for kwargs in (
            {"query": "x" * 201},
            {"query": None},
            {"limit": 0},
            {"limit": 21},
            {"limit": True},
            {"intent": "unknown"},
            {"message_id": "x" * 4097},
        ):
            with self.assertRaises(ValueError):
                self.search(**kwargs)
