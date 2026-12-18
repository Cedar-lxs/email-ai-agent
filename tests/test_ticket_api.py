"""通过实际 Flask 鉴权和临时数据库覆盖人工工单处理，禁止触发外发。"""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.web.app import create_app


class TicketApiTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.db = EmailDB(str(Path(root.name) / "tickets.db"))
        self.addCleanup(self.db.conn.close)
        self.sender = Mock()
        self.mid = "<case/1+2@local.invalid>"
        self.db.mark_processed(
            self.mid,
            "PoE 故障",
            "user@example.org",
            status="escalated",
            original_body="PRIVATE-BODY",
        )
        self.db.mark_processed("draft", "other", "user@example.org", status="draft_ready")
        agent = SimpleNamespace(db=self.db, sender=self.sender, mail_jobs=MailJobStore(self.db))
        self.app = create_app(agent=agent, testing=True)
        self.client = self.app.test_client()
        password = "LocalTicketTest!2026"
        setup = self.client.post(
            "/api/auth/setup",
            json={
                "username": "operator",
                "password": password,
                "confirm_password": password,
            },
        )
        self.headers = {"X-CSRF-Token": setup.get_json()["csrf_token"]}
        self.detail = "/api/tickets/detail?message_id=" + quote(self.mid, safe="")
        self.write = "/api/tickets/actions?message_id=" + quote(self.mid, safe="")

    def update(self, **data):
        return self.client.post(self.write, json=data, headers=self.headers)

    def test_requires_auth_and_actor_comes_from_session(self):
        anon = self.app.test_client()
        self.assertEqual(anon.get("/api/tickets").status_code, 401)
        self.assertEqual(anon.get(self.detail).status_code, 401)
        self.assertEqual(anon.post(self.write, json={}).status_code, 401)
        self.assertEqual(self.client.post(self.write, json={}).status_code, 403)
        fake = self.update(action="claim", version=0, actor="spoof")
        self.assertEqual(fake.status_code, 400)
        self.assertEqual(self.client.get(self.detail).get_json()["version"], 0)

    def test_list_filter_detail_and_non_ticket_do_not_leak_unnecessary_fields(self):
        page = self.client.get("/api/tickets?query=PoE&page_size=999").get_json()
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["page_size"], 100)
        self.assertEqual(page["counts"]["unassigned"], 1)
        self.assertEqual(page["tickets"][0]["message_id"], self.mid)
        self.assertNotIn("PRIVATE-BODY", str(page))
        self.assertNotIn("PRIVATE-BODY", str(self.client.get(self.detail).get_json()))
        self.assertEqual(self.client.get("/api/tickets/detail?message_id=draft").status_code, 404)
        self.assertEqual(self.client.get("/api/tickets/detail?message_id=missing").status_code, 404)
        self.assertEqual(self.client.get("/api/tickets?page=abc").status_code, 400)
        self.assertEqual(self.client.get("/api/tickets?status=sent").status_code, 400)
        self.assertEqual(self.client.get("/api/tickets?page=9999999999999999999").status_code, 400)

    def test_leading_slash_and_special_characters_cannot_address_another_ticket(self):
        for mid in ("/legacy+id@local", "legacy+id@local"):
            self.db.mark_processed(mid, "test", "sender@example.org", status="escalated")
        response = self.client.post(
            "/api/tickets/actions",
            query_string={"message_id": "/legacy+id@local"},
            json={"action": "claim", "version": 0},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["message_id"], "/legacy+id@local")
        unchanged = self.client.get(
            "/api/tickets/detail", query_string={"message_id": "legacy+id@local"}
        )
        self.assertEqual(unchanged.get_json()["version"], 0)
        self.assertEqual(
            self.client.get("/api/tickets/detail?message_id=a&message_id=b").status_code, 400
        )

    def test_handle_resolve_and_reopen_without_changing_delivery_or_sending_mail(self):
        current = self.update(action="claim", version=0)
        self.assertEqual(current.status_code, 200)
        self.assertEqual(current.get_json()["assignee"], "operator")
        self.assertEqual(self.update(action="assign", version=0, assignee="王工").status_code, 409)
        self.assertEqual(
            self.update(action="wait", version=1, note="等待测试结果").status_code, 200
        )
        self.assertEqual(self.update(action="resolve", version=2, note="已核实").status_code, 200)
        self.assertEqual(self.client.get("/api/tickets").get_json()["total"], 0)
        result = self.update(action="reopen", version=3, note="客户补充信息").get_json()
        self.assertEqual(result["status"], "in_progress")
        self.assertEqual(result["version"], 4)
        self.assertEqual(len(result["history"]), 4)
        self.assertEqual({item["actor"] for item in result["history"]}, {"operator"})
        self.assertEqual(self.db.get_email(self.mid)["status"], "escalated")
        self.assertEqual(self.sender.mock_calls, [])
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM outbound_deliveries").fetchone()[0], 0
        )

    def test_rejects_invalid_json_and_invalid_action_parameters_without_mutation(self):
        for data in (
            [],
            {"action": "claim"},
            {"action": "claim", "version": False},
            {"action": "claim", "version": -1},
            {"action": "claim", "version": "0"},
            {"action": "claim", "version": 0, "note": ["x"]},
            {"action": "bad", "version": 0},
            {"action": ["claim"], "version": 0},
            {"action": "assign", "version": 0, "assignee": ""},
        ):
            with self.subTest(data=data):
                self.assertEqual(
                    self.client.post(self.write, json=data, headers=self.headers).status_code, 400
                )
        self.assertEqual(self.client.get(self.detail).get_json()["version"], 0)
