"""用临时数据库及本地 EML 验证过滤箱，测试不连接邮箱。"""

import asyncio
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.mail_worker import MailJobWorker
from email_agent.application.support_analytics import SupportAnalytics
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.mail_fetcher import MailFetcher
from email_agent.infrastructure.mail_filter_store import (
    MailFilterStore,
    filter_reason,
    record_filtered,
)
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.mail_scope import register_mail_scope
from email_agent.infrastructure.raw_mail_spool import RawMailSpool
from email_agent.infrastructure.ticket_store import TicketStore
from email_agent.web.app import create_app


class FilterTests(unittest.TestCase):
    """验证过滤规则、单封例外、原件可信性和人工恢复后的可见范围。"""

    def setUp(self):
        """建立隔离的收件任务、工单、原件及纯本地解析器。"""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.db = EmailDB(str(root / "inbox.db"))
        self.addCleanup(self.db.conn.close)
        self.account = "support@example.org"
        self.sender = "notice@facebookmail.com"
        self.spool = RawMailSpool(root / "raw")
        self.jobs = MailJobStore(self.db)
        self.jobs.bind_mailbox(self.account, self.spool)
        self.parser = MailFetcher("localhost", 993, self.account, "test").parse_raw_email
        self.agent = SimpleNamespace(
            db=self.db,
            mail_jobs=self.jobs,
            raw_spool=self.spool,
            mail_account=self.account,
            worker=SimpleNamespace(parse_raw_email=self.parser),
            sender=Mock(),
        )
        self.store = MailFilterStore(self.agent)
        self.tickets = TicketStore(self.db)

    def test_restore_only_selected_history_retains_original_business_state(self):
        """即使主题和正文完全相同，恢复也仅作用于选中编号。"""
        for key in ("first", "other"):
            self.db.mark_processed(
                key, "same", self.sender, status="escalated", original_body="secret"
            )
            self.db.save_conversation(self.sender, key, "customer", "secret")
        self.db.mark_processed("answered", "Replied", self.sender, status="replied")
        self.assertEqual(self.store.list_filtered()["total"], 3)
        self.assertNotIn("secret", str(self.store.list_filtered()))
        self.assertEqual(self.db.count_emails(), 0)
        self.store.restore("history", "first", "operator")
        self.assertEqual(self.db.count_emails(), 1)
        self.assertEqual(self.db.count_customer_tickets(self.sender), 1)
        self.assertEqual(len(self.db.get_history_for_sender(self.sender)), 1)
        self.assertEqual(self.tickets.list_tickets()["total"], 1)
        self.assertEqual(SupportAnalytics(self.db).summary()["excluded"], 2)
        with self.assertRaises(ValueError):
            self.store.restore("history", "first", "operator")
        self.store.restore("history", "answered", "operator")
        self.assertEqual(self.db.get_email("answered")["status"], "replied")
        self.assertEqual(self.store.list_filtered()["total"], 1)

    def test_readonly_snapshot_sees_single_recovery_after_commit(self):
        """报表读取快照保持稳定，两名操作员同时恢复时只允许一人成功。"""
        self.db.mark_processed("item", "Message", self.sender, status="escalated")

        def restore_once(actor):
            """模拟不同工位恢复同一封邮件，第二次须返回状态冲突。"""
            try:
                return self.store.restore("history", "item", actor)
            except ValueError:
                return "conflict"

        uri = Path(self.db.db_path).as_uri() + "?mode=ro"
        query = """SELECT COUNT(*) FROM processed_emails
                   WHERE NOT mail_excluded(sender,subject,original_body,message_id)"""
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            register_mail_scope(conn)
            conn.execute("BEGIN")
            self.assertEqual(conn.execute(query).fetchone()[0], 0)
            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(restore_once, ("first", "second")))
            self.assertCountEqual(outcomes, ["item", "conflict"])
            self.assertEqual(conn.execute(query).fetchone()[0], 0)
            conn.commit()
            self.assertEqual(conn.execute(query).fetchone()[0], 1)

    def test_allowlist_overrides_builtin_and_keyword_only_for_new_messages(self):
        """白名单只影响新件，不改变旧件或删除规则前已经放行的来信。"""
        msg = SimpleNamespace(sender=self.sender.upper(), subject="PROMO", body_text="", bulk=False)
        self.db.mark_processed("old", "PROMO", self.sender)
        self.store.add_rule("keyword", "ＰＲＯＭＯ", "operator")
        allow = self.store.add_rule("allow", self.sender, "operator")
        self.assertEqual(filter_reason(self.db.conn, msg), "")
        self.db.mark_processed("new", "PROMO", msg.sender)
        self.assertEqual(self.db.count_emails(), 1)
        self.store.remove_rule(allow, "operator")
        self.assertEqual(filter_reason(self.db.conn, msg), "facebook")
        self.assertEqual(self.db.count_emails(), 1)
        self.assertEqual(self.store.list_filtered()["items"][0]["id"], "old")
        msg.sender = "another@example.org"
        self.assertEqual(filter_reason(self.db.conn, msg), "keyword")
        msg.subject, msg.body_text = "Support", "Question\n> promo"
        self.assertEqual(filter_reason(self.db.conn, msg), "")
        msg.body_text = "Check this promo"
        self.assertEqual(filter_reason(self.db.conn, msg), "keyword")

    def test_invalid_or_overlapping_rules_and_no_substring_blocking(self):
        """仅接受唯一完整邮箱地址或有效的字面关键词，明确拒绝矛盾规则。"""
        for kind, value in (
            ("allow", "@example.org"),
            ("block", "x@org, y@org"),
            ("allow", "*@example.org"),
            ("block", "abc"),
            ("block", "a@org\nx"),
            ("keyword", ""),
            ("bad", "abc"),
        ):
            with self.assertRaises(ValueError):
                self.store.add_rule(kind, value, "operator")
        self.store.add_rule("block", "Spam@example.org", "operator")
        for kind in ("allow", "block"):
            with self.assertRaises(ValueError):
                self.store.add_rule(kind, "spam@example.org", "operator")
        msg = SimpleNamespace(sender="spam@example.org", subject="", body_text="", bulk=False)
        self.assertEqual(filter_reason(self.db.conn, msg), "blocked_sender")
        msg.sender = "notspam@example.org"
        self.assertEqual(filter_reason(self.db.conn, msg), "")
        self.assertEqual(len(self.store.rules()), 1)

    def _new_job(self):
        """模拟新过滤任务，原始字节只存放在独立暂存区。"""
        raw = b"From: notice@facebookmail.com\r\nSubject: News\r\nMessage-ID: <new>\r\n\r\nPRIVATE BODY"
        mail = self.parser(raw)
        file = self.spool.store("j1", raw)
        self.jobs.record_discovery(
            job_id="j1",
            account=self.account,
            folder="INBOX",
            uid_validity="7",
            imap_uid=1,
            message_id=mail.message_id,
            raw_path=self.spool.storage_key(file.path),
            raw_sha256=file.sha256,
        )
        with self.db.conn as conn:
            conn.execute("UPDATE mail_jobs SET status='skipped_promotion' WHERE id='j1'")
            record_filtered(conn, "j1", mail, "facebook")
        return Path(file.path)

    def test_worker_applies_recent_rule_and_supports_manual_recovery(self):
        """实际收件任务命中关键词即停止工作，移除规则后仍能核实误拦再转人工。"""
        raw = b"From: customer@example.org\r\nSubject: Request for demo\r\nMessage-ID: <sample>\r\n\r\nInfo"
        file = self.spool.store("flow", raw)
        self.jobs.record_discovery(
            job_id="flow",
            account=self.account,
            folder="INBOX",
            uid_validity="7",
            imap_uid=2,
            message_id="sample",
            raw_path=self.spool.storage_key(file.path),
            raw_sha256=file.sha256,
        )
        worker = MailJobWorker(self.jobs, self.spool, parse_raw_email=self.parser)
        rule = self.store.add_rule("keyword", "for demo", "operator")
        handler = AsyncMock()
        result = asyncio.run(worker.run_available(handler))
        handler.assert_not_awaited()
        self.assertEqual(result[0].status, "skipped_promotion")
        self.store.remove_rule(rule, "operator")
        self.assertEqual(self.store.list_filtered()["items"][0]["reason"], "keyword")
        self.assertEqual(self.store.preview("job", "flow")["body"], "Info")
        self.assertEqual(self.store.restore("job", "flow", "operator"), "sample")
        self.assertEqual(self.db.get_email("sample")["status"], "escalated")
        with self.assertRaises(ValueError):
            self.store.preview("job", "flow")
        self.assertFalse(asyncio.run(worker.run_available(handler)))
        self.assertFalse(self.jobs.jobs_ready_to_mark_seen())

    def test_restore_skipped_job_to_manual_without_seen_or_delivery(self):
        """新件恢复后可直接在工单页查阅，禁止自动投递和同步已读。"""
        self._new_job()
        box = self.store.list_filtered(query="NEWS")
        self.assertEqual(box["total"], 1)
        self.assertNotIn("PRIVATE BODY", str(box))
        self.assertTrue(box["items"][0]["recoverable"])
        self.assertEqual(self.store.restore("job", "j1", "operator"), "new")
        self.assertEqual(self.db.count_emails(), 1)
        self.assertEqual(self.db.get_email("new")["status"], "escalated")
        self.assertEqual(self.db.get_email("new")["original_body"], "PRIVATE BODY")
        self.assertEqual(self.tickets.list_tickets()["total"], 1)
        self.assertEqual(self.store.list_filtered()["total"], 0)
        self.assertEqual(self.jobs.jobs_ready_to_mark_seen(), [])
        self.agent.sender.send_reply.assert_not_called()
        with self.assertRaises((ValueError, LookupError)):
            self.store.restore("job", "j1", "operator")

    def test_restore_untrusted_or_pruned_raw_is_rejected(self):
        """原件已清理、损坏或邮箱绑定不符时不产生新工单。"""
        file = self._new_job()
        with self.db.conn as conn:
            conn.execute("UPDATE mail_jobs SET account='wrong@example.org'")
        with self.assertRaises((ValueError, LookupError)):
            self.store.restore("job", "j1", "operator")
        with self.db.conn as conn:
            conn.execute("UPDATE mail_jobs SET account=?", (self.account,))
        file.write_bytes(b"tampered")
        with self.assertRaises(ValueError):
            self.store.restore("job", "j1", "operator")
        self.jobs.record_raw_pruned("j1")
        self.assertFalse(self.store.list_filtered()["items"][0]["recoverable"])
        with self.assertRaises(ValueError):
            self.store.preview("job", "j1")
        with self.assertRaises(ValueError):
            self.store.restore("job", "j1", "operator")
        self.assertIsNone(self.db.get_email("new"))

    def test_api_authentication_rule_management_and_single_recovery(self):
        """接口使用登录身份与防伪令牌，不接受客户端指定操作人。"""
        self.db.mark_processed(
            "old", "old", self.sender, status="escalated", original_body="A" * 6000
        )
        app = create_app(agent=self.agent, testing=True)
        client = app.test_client()
        url = "/api/mail-filters"
        self.assertEqual(client.get(url).status_code, 401)
        preview = {"source": "history", "id": "old"}
        self.assertEqual(client.post(url + "/preview", json=preview).status_code, 401)
        auth = client.post(
            "/api/auth/setup",
            json={
                "username": "operator",
                "password": "Test-Local12345",
                "confirm_password": "Test-Local12345",
            },
        )
        headers = {"X-CSRF-Token": auth.get_json()["csrf_token"]}
        response = client.post(url + "/preview", json=preview, headers=headers)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertTrue(response.get_json()["truncated"])
        self.assertLess(len(response.get_json()["body"]), 6000)
        rule = {"kind": "keyword", "value": "contact list"}
        self.assertEqual(client.post(url + "/rules", json=rule).status_code, 403)
        self.assertEqual(
            client.post(
                url + "/rules", json={**rule, "actor": "fake"}, headers=headers
            ).status_code,
            400,
        )
        self.assertEqual(client.post(url + "/rules", json=rule, headers=headers).status_code, 201)
        result = client.get(url).get_json()
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["rules"][0]["value"], rule["value"])
        delete = {"id": result["rules"][0]["id"]}
        self.assertEqual(
            client.post(url + "/rules/remove", json=delete, headers=headers).status_code, 200
        )
        recovery = {"source": "history", "id": "old"}
        self.assertEqual(
            client.post(url + "/restore", json=recovery, headers=headers).status_code, 200
        )
        self.assertEqual(client.get(url).get_json()["total"], 0)
        self.assertEqual(
            client.post(url + "/preview", json=preview, headers=headers).status_code, 409
        )
