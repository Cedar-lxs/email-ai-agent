import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.delivery_service import DeliveryService
from email_agent.application.knowledge_service import KnowledgeService
from email_agent.application.review_service import ReviewService
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.knowledge.lexical import LexicalKnowledgeRetriever
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.mail_sender import (
    MailSender,
    SmtpDeliveryResult,
    SmtpOutcome,
)
from email_agent.web.app import create_app


class CapturingSender(MailSender):
    def __init__(self):
        super().__init__("test", 465, "agent@test", "secret")
        self.last_message = None

    def deliver_message(self, message, timeout, before_send):
        before_send()
        self.last_message = message
        return SmtpDeliveryResult(SmtpOutcome.ACCEPTED)


class WebTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.temp_root = Path(self.temp.name)
        knowledge_dir = self.temp_root / "knowledge"
        knowledge_dir.mkdir()
        (knowledge_dir / "base.md").write_text("# GPS208\n参数", encoding="utf-8")
        self.db = EmailDB(str(self.temp_root / "web.db"))
        sender = CapturingSender()
        self.sender = sender
        retriever = LexicalKnowledgeRetriever(knowledge_dir)
        delivery = DeliveryService(MailJobStore(self.db), sender)
        review = ReviewService(self.db, delivery, self.temp_root / "drafts")
        knowledge = KnowledgeService(knowledge_dir, retriever)
        self.db.mark_processed(
            "m1", "GPS208", "customer@test", "技术参数咨询", "neutral", "draft_ready", "客户问题"
        )
        path = sender.save_draft(
            "customer@test", "GPS208", "草稿", str(self.temp_root / "drafts"), "m1"
        )
        self.db.update_status("m1", "draft_ready", "草稿", path)
        fake_fetcher = SimpleNamespace(connect=lambda: None, disconnect=lambda: None)
        fake_ai = SimpleNamespace(_call_llm=lambda prompt, max_tokens: "OK")
        agent = SimpleNamespace(
            db=self.db,
            sender=sender,
            review=review,
            retriever=retriever,
            kb=retriever,
            config={
                "workflow": {"mode": "semi_auto", "auto_reply_types": ["故障排查"]},
                "mail": {
                    "account": "agent@test",
                    "password": "secret",
                    "imap_server": "imap.test",
                    "imap_port": 993,
                    "smtp_server": "smtp.test",
                    "smtp_port": 465,
                    "poll_interval": 300,
                },
                "ai": {
                    "provider": "test",
                    "model": "test-model",
                    "api_base": "https://ai.test",
                    "api_key": "secret",
                },
                "rag": {"mode": "lexical", "top_k": 3, "min_confidence": 0.5},
            },
            mode="semi_auto",
            ai=fake_ai,
            _fetcher=lambda: fake_fetcher,
        )
        self.app = create_app(agent, review, knowledge, True)
        self.client = self.app.test_client()
        setup = self.client.post(
            "/api/auth/setup",
            json={
                "username": "admin",
                "password": "SecureAdmin!2026",
                "confirm_password": "SecureAdmin!2026",
            },
        )
        self.assertEqual(setup.status_code, 201)
        self.auth_headers = {"X-CSRF-Token": setup.get_json()["csrf_token"]}

    def tearDown(self):
        self.db.conn.close()
        self.temp.cleanup()

    def test_spa_routes_and_legacy_mail_redirects(self):
        for legacy, target in (("/mail", "/mails"), ("/mail/m1", "/mails/m1")):
            response = self.client.get(legacy, follow_redirects=False)
            self.assertEqual(response.status_code, 308)
            self.assertEqual(response.headers["Location"], target)
        for route in ("/mails", "/mails/m1", "/knowledge", "/settings"):
            response = self.client.get(route)
            self.assertEqual(response.status_code, 200)
            self.assertIn(b'<div id="app">', response.data)
            response.close()
        self.assertEqual(self.client.post("/mode").status_code, 405)
        self.assertEqual(self.client.post("/knowledge/upload").status_code, 405)

    def test_knowledge_api_manages_files_and_index(self):
        self.assertEqual(
            self.client.get("/api/knowledge", headers=self.auth_headers).status_code, 200
        )
        upload = self.client.post(
            "/api/knowledge/upload",
            data={
                "files": (
                    io.BytesIO(
                        "# POE208D\nPOE208D 提供八个 POE 端口并支持标准网络设备连接。".encode()
                    ),
                    "poe.md",
                )
            },
            content_type="multipart/form-data",
            headers=self.auth_headers,
        )
        self.assertEqual(upload.status_code, 200)
        self.assertTrue((self.temp_root / "knowledge" / "poe.md").is_file())
        self.assertEqual(
            self.client.post("/api/knowledge/rebuild", headers=self.auth_headers).status_code, 200
        )
        deletion = self.client.post(
            "/api/knowledge/delete", json={"names": ["poe.md"]}, headers=self.auth_headers
        )
        self.assertEqual(deletion.status_code, 200)
        self.assertFalse((self.temp_root / "knowledge" / "poe.md").exists())

    def test_settings_and_invalid_api_responses(self):
        settings = self.client.get("/api/settings", headers=self.auth_headers)
        self.assertEqual(settings.status_code, 200)
        self.assertNotIn("password", settings.get_json()["mail"])
        self.assertNotIn("api_key", settings.get_json()["ai"])
        self.assertEqual(
            self.client.put(
                "/api/settings/mode", json={"mode": "unsafe"}, headers=self.auth_headers
            ).status_code,
            400,
        )
        updated = self.client.put(
            "/api/settings/mode", json={"mode": "full_auto"}, headers=self.auth_headers
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(self.db.get_setting("workflow_mode"), "full_auto")
        unknown = self.client.get("/api/not-a-real-endpoint", headers=self.auth_headers)
        self.assertEqual(unknown.status_code, 404)
        self.assertTrue(unknown.is_json)
        self.assertEqual(
            self.client.get("/api/mails?page=invalid", headers=self.auth_headers).status_code, 400
        )

    def add_mail_batch(self):
        # 同一秒批量收件时，每封邮件只在四个可搜索字段中的一个包含关键词。
        rows = []
        for index in range(1, 208):
            fields = ["Link down", "user@example.test", "网络连接", "No link"]
            fields[index % 4] = "needle"
            rows.append((f"draft-{index}", "draft_ready", *fields))
        rows.append(("sent", "replied", "needle", "user@example.test", "网络连接", "No link"))
        with self.db.conn:
            self.db.conn.execute(
                "UPDATE processed_emails SET received_at='2025-01-02' WHERE message_id='m1'"
            )
            self.db.conn.executemany(
                """
                INSERT INTO processed_emails
                    (message_id, status, subject, sender, intent, original_body, received_at)
                VALUES (?, ?, ?, ?, ?, ?, '2025-01-01 12:00:00')
                """,
                rows,
            )

    def mail_page(self, **params):
        result = self.client.get("/api/mails", query_string=params, headers=self.auth_headers)
        self.assertEqual(result.status_code, 200)
        return result.get_json()

    def test_mail_search_pages_past_200_with_stable_order_and_filtered_total(self):
        self.add_mail_batch()
        ids = []
        for page in (10, 11, 12):
            result = self.mail_page(q="  needle  ", page=page, page_size=20)
            self.assertEqual(result["total"], 207)
            self.assertEqual((result["page"], result["page_size"]), (page, 20))
            self.assertEqual(len(result["mails"]), {10: 20, 11: 7, 12: 0}[page])
            ids.extend(row["message_id"] for row in result["mails"])
        self.assertEqual(ids, [f"draft-{index}" for index in range(27, 0, -1)])
        self.assertEqual(self.mail_page(status="all", q="needle")["total"], 208)
        self.assertEqual(self.mail_page(status="replied", q="needle")["total"], 1)
        self.assertEqual(self.mail_page(q="unknown-keyword")["total"], 0)

    def test_mail_pages_use_all_matching_rows_and_preserve_bounds(self):
        self.add_mail_batch()
        result = self.mail_page(status="all", page=3, page_size=500)
        self.assertEqual(result["total"], 209)
        self.assertEqual(result["page_size"], 100)
        self.assertEqual(len(result["mails"]), 9)
        first = self.mail_page(status="invalid", page=0, page_size=0)
        self.assertEqual(first["total"], 208)
        self.assertEqual((first["page"], first["page_size"]), (1, 1))
        self.assertEqual(first["mails"][0]["message_id"], "m1")
        self.assertEqual(self.mail_page(page=10**30)["mails"], [])

    def test_cli_draft_list_includes_every_pending_message(self):
        self.add_mail_batch()
        drafts = self.db.get_pending_drafts()
        self.assertEqual(len(drafts), 208)
        self.assertEqual(drafts[-1]["message_id"], "draft-1")
        self.assertTrue({"message_id", "sender", "subject", "draft_path"} <= set(drafts[0].keys()))

    def test_database_only_returns_requested_page_to_python(self):
        self.add_mail_batch()
        loaded = []
        original = self.db.conn.row_factory

        def count_mail_rows(cursor, values):
            row = original(cursor, values)
            if "message_id" in row.keys():
                loaded.append(row["message_id"])
            return row

        self.db.conn.row_factory = count_mail_rows
        try:
            result = self.mail_page(status="all", page=5, page_size=3)
        finally:
            self.db.conn.row_factory = original
        self.assertEqual(loaded, [row["message_id"] for row in result["mails"]])
        self.assertEqual(len(loaded), 3)

    def test_customer_history_counts_all_tickets_before_limiting_results(self):
        self.add_mail_batch()
        result = self.client.get(
            "/api/customers/USER@example.test/history?limit=5", headers=self.auth_headers
        )
        self.assertEqual(result.status_code, 200)
        data = result.get_json()
        self.assertEqual(data["total"], 156)
        self.assertEqual(len(data["tickets"]), 5)
        self.assertEqual(data["tickets"][0]["message_id"], "sent")

    def test_repaired_message_is_accessible_and_deletable_via_api(self):
        self.db.conn.execute("""INSERT INTO processed_emails
            (message_id, subject, sender, received_at, status, original_body)
            VALUES ('', 'TEST-E2E-GPS208', 'legacy@test', '2026-07-27 18:02:21', 'draft_ready', '历史邮件')""")
        self.db.conn.commit()
        self.db._repair_missing_message_ids()
        item = self.db.conn.execute(
            "SELECT * FROM processed_emails WHERE subject='TEST-E2E-GPS208'"
        ).fetchone()
        self.assertTrue(item["message_id"].startswith("generated-"))
        self.assertEqual(
            self.client.get(
                f"/api/mails/{item['message_id']}", headers=self.auth_headers
            ).status_code,
            200,
        )
        response = self.client.post(
            "/api/mails/delete",
            json={"message_ids": [item["message_id"]]},
            headers=self.auth_headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.db.get_email(item["message_id"]))

    def test_approve_sends_the_current_edited_body_without_a_separate_save(self):
        response = self.client.post(
            "/api/mails/m1/approve",
            json={"body": "这是审核后修改的最终回复。"},
            headers=self.auth_headers,
        )

        self.assertEqual(response.status_code, 200)
        body = self.sender.last_message.get_payload(decode=True).decode("utf-8")
        self.assertIn("这是审核后修改的最终回复。", body)
        row = self.db.get_email("m1")
        self.assertEqual(row["status"], "replied")
        self.assertEqual(row["draft_text"], "这是审核后修改的最终回复。")


if __name__ == "__main__":
    unittest.main()
