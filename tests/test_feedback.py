"""用临时数据库验证工作台质量反馈，覆盖身份、并发、统计和删除。"""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.infrastructure.database import EmailDB
from email_agent.web.app import create_app


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        """创建独立测试邮箱和管理员会话，禁止投递真实邮件。"""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = EmailDB(str(Path(folder.name) / "feedback.db"))
        self.addCleanup(self.db.conn.close)
        self.mid = "/case+draft@local.invalid"  # 验证带斜线、加号的邮件编号。
        for mid, status in (
            (self.mid, "draft_ready"),
            ("manual", "escalated"),
            ("accepted", "replied"),
            ("closed", "rejected"),
            ("pending", "pending"),
        ):
            self.db.mark_processed(mid, "Test", "user@example.org", status=status)
        self.sender = Mock()  # 反馈操作不允许调用发信服务。
        self.app = create_app(agent=SimpleNamespace(db=self.db, sender=self.sender), testing=True)
        self.client = self.app.test_client()
        password = "LocalFeedback2026!"
        response = self.client.post(
            "/api/auth/setup",
            json={"username": "staff", "password": password, "confirm_password": password},
        )
        self.headers = {"X-CSRF-Token": response.get_json()["csrf_token"]}

    def detail(self, mid=None):
        """查询指定邮件可用的反馈标签和最近的评价记录。"""
        return self.client.get(
            "/api/feedback", query_string={"message_id": mid if mid is not None else self.mid}
        )

    def submit(self, code="correct", **fields):
        """按页面首次加载的邮件状态和反馈版本提交，允许针对测试场景覆盖字段。"""
        payload = {"message_id": self.mid, "status": "draft_ready", "version": 0, "code": code}
        return self.client.post("/api/feedback", json={**payload, **fields}, headers=self.headers)

    def test_auth_csrf_and_schema_validation(self):
        """未认证、缺少防伪令牌、伪造操作人或错误请求均不写入评价。"""
        anon = self.app.test_client()
        self.assertEqual(anon.get("/api/feedback").status_code, 401)
        self.assertEqual(anon.get("/api/feedback/summary").status_code, 401)
        self.assertEqual(anon.post("/api/feedback", json={}).status_code, 401)
        self.assertEqual(self.client.post("/api/feedback", json={}).status_code, 403)
        for fields in (
            {"actor": "admin"},
            {"version": True},
            {"version": -1},
            {"note": []},
            {"note": "x" * 501},
            {"note": "\x00"},
            {"code": []},
            {"code": "unknown"},
            {"message_id": ""},
            {"status": True},
        ):
            with self.subTest(fields=fields):
                self.assertEqual(self.submit(**fields).status_code, 400)
        self.assertEqual(self.detail("absent").status_code, 404)
        self.assertEqual(self.submit(message_id="absent").status_code, 404)
        self.assertEqual(self.detail("pending").status_code, 404)
        self.assertEqual(self.detail().get_json()["version"], 0)

    def test_update_keeps_audit_trail_without_triggering_approval(self):
        """同一版本只允许一个修改，保留历史，并确保发信及草稿不被改动。"""
        before = dict(self.db.get_email(self.mid))
        first = self.submit("partial", note="  尚需补充步骤  ")
        self.assertEqual(first.status_code, 200)
        self.assertIn("no-store", first.headers["Cache-Control"])
        self.assertEqual(first.get_json()["version"], 1)
        self.assertEqual(self.submit("model_error").status_code, 409)
        self.assertEqual(self.submit("correct", version=1).status_code, 200)
        detail = self.detail().get_json()
        self.assertEqual(detail["version"], 2)
        self.assertEqual(detail["current"]["actor"], "staff")
        self.assertEqual(detail["current"]["code"], "correct")
        self.assertEqual(detail["history"][0]["note"], "尚需补充步骤")
        self.assertEqual(dict(self.db.get_email(self.mid)), before)
        self.sender.send_reply.assert_not_called()
        self.db.update_status(self.mid, "replied")
        self.assertEqual(self.submit("incorrect", version=2).status_code, 409)

    def test_summary_counts_each_mail_once_and_separates_external_handling(self):
        """仅统计最后一次反馈，转人工和其他渠道处理不计入回复质量样本。"""
        self.assertEqual(self.submit("incorrect").status_code, 200)
        self.assertEqual(self.submit("correct", version=1, note="PRIVATE").status_code, 200)
        self.assertEqual(
            self.submit("correct", message_id="manual", status="escalated").status_code, 400
        )
        for mid, status, code in (
            ("manual", "escalated", "classification_error"),
            ("accepted", "replied", "model_error"),
            ("closed", "rejected", "handled_elsewhere"),
        ):
            result = self.submit(code, message_id=mid, status=status)
            self.assertEqual(result.status_code, 200)
        response = self.client.get("/api/feedback/summary")
        self.assertIn("no-store", response.headers["Cache-Control"])
        summary = response.get_json()
        self.assertEqual(summary["total"], 4)
        self.assertEqual(summary["counts"], {"answer": 2, "routing": 1, "external": 1})
        labels = {item["code"]: item["count"] for item in summary["labels"]}
        self.assertEqual(labels["correct"], 1)
        self.assertEqual(labels["incorrect"], 0)
        for private in ("PRIVATE", "staff", self.mid):
            self.assertNotIn(private, str(summary))

    def test_deleted_and_excluded_messages_do_not_contaminate_results(self):
        """排除广告且防止同一编号复用后读取已删除的反馈。"""
        self.assertEqual(self.submit().status_code, 200)
        with self.db.conn as conn:
            conn.execute(
                "UPDATE processed_emails SET sender='notify@facebookmail.com' WHERE message_id=?",
                (self.mid,),
            )
        self.assertEqual(self.client.get("/api/feedback/summary").get_json()["total"], 0)
        self.assertEqual(self.submit(version=1).status_code, 404)
        self.db.delete_emails([self.mid])
        self.db.mark_processed(self.mid, "New", "user@example.org", status="draft_ready")
        self.assertEqual(self.detail().get_json()["version"], 0)
