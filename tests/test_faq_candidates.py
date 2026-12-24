"""用临时邮件库和本地假索引验证候选 FAQ，测试不连接真实邮箱或模型。"""

import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.faq_candidates import FaqCandidates, FaqConflict
from email_agent.application.faq_templates import extract_article
from email_agent.application.knowledge_service import KnowledgeService
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.feedback_store import FeedbackStore
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.ticket_store import TicketStore
from email_agent.web.app import create_app


class FaqCandidateTests(unittest.TestCase):
    """验证问题提炼、审核权限、源案例有效性和知识发布回滚。"""

    def setUp(self):
        """隔离邮件数据库、知识目录和发送服务。"""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.db = EmailDB(str(root / "cases.db"))  # 当前测试独享的邮件库。
        self.addCleanup(self.db.conn.close)
        MailJobStore(self.db)
        self.feedback = FeedbackStore(self.db)  # 人工质量评价。
        self.tickets = TicketStore(self.db)  # 转人工与结案记录。
        self.folder = root / "kb"  # 临时发布目录。
        self.index = Mock(entries=[], last_rebuild={})  # 仅记录测试目录下的文件。
        self.index.rebuild.side_effect = self.rebuild
        self.index.get_stats.return_value = {}
        self.knowledge = KnowledgeService(self.folder, self.index)  # 使用真实的原子发布及回滚流程。
        self.faq = FaqCandidates(self.db, self.knowledge)  # 被测候选服务。

    def rebuild(self):
        """模拟索引重建成功，登记生成的文件名。"""
        self.index.entries = [{"source": p.name} for p in self.folder.glob("*.md")]
        return SimpleNamespace(errors=[])

    def sent(self, key="mail", *, delivery="accepted", sender="person@example.org", code="correct"):
        """准备带有隐私信息、审核记录和投递结果的邮件。"""
        self.db.mark_processed(
            key,
            "Alice PoE power issue 15912345678",
            sender,
            status="replied",
            intent="故障排查",
            original_body="PRIVATE_TEXT, password=SECRET. PoE camera offline 10.0.0.1",
        )
        with self.db.conn as conn:
            conn.execute(
                """INSERT INTO outbound_deliveries
                (id,business_message_id,email_message_id,recipient,subject,body,body_sha256,status,
                 created_by,created_at,completed_at)
                VALUES (?,?,?,?,?,?,?,?,'worker','2026-03-12','2026-03-12')""",
                (
                    key,
                    key,
                    "<" + key + ">",
                    sender,
                    "reply",
                    "Check the power budget. PRIVATE_REPLY person@example.org SN000012345678",
                    "hash",
                    delivery,
                ),
            )
        if code:
            self.feedback.save(
                key, status="replied", code=code, actor="agent", note="PRIVATE_NOTE", version=0
            )

    def test_camera_faq_never_recommends_switch_management_steps(self):
        """摄像头应用问题仅提取通用核对项，不套用交换机名称、供电预算或 VLAN。"""
        for issue in ("Amitres APP 摄像头离线", "Amitres 无法绑定", "My camera is offline"):
            with self.subTest(issue=issue):
                article = extract_article(
                    issue, "Check the power budget. Check VLAN. Check firmware version.", "故障排查"
                )
                self.assertEqual(article["product_type"], "摄像头")
                self.assertIn("摄像头", article["standard_question"])
                self.assertIn("firmware", article["english_reply"])
                self.assertNotIn("交换机", str(article))
                self.assertNotIn("switch", article["english_reply"])
                self.assertNotIn("VLAN", str(article))

    def test_camera_power_issue_does_not_change_product_after_checking_switch(self):
        """排查摄像头离线时顺带提到上游交换机，不能把故障主体改为交换机。"""
        article = extract_article("摄像头离线", "Check the switch power budget.", "故障排查")
        self.assertEqual(article["product_type"], "摄像头")
        self.assertNotIn("switch", article["english_reply"])

    def test_faq_device_is_resolved_from_entire_app_name_or_left_for_review(self):
        """交换机应用完整名称可复用交换机模板，混合应用时保留空白请审核员确认。"""
        request = "Amitres IOT 设备离线"
        article = extract_article(request, "Check power budget.", "故障排查")
        self.assertEqual(article["product_type"], "交换机")
        self.assertIn("budget", article["english_reply"])
        mixed = extract_article(
            request, "Use Amitres for the camera. Check power budget.", "故障排查"
        )
        self.assertEqual(mixed["product_type"], "")
        self.assertEqual(mixed["standard_question"], "")
        self.assertEqual(mixed["general_steps"], [])
        self.assertEqual(mixed["english_reply"], "")

    def test_generation_is_private_idempotent_and_has_no_side_effects(self):
        """并发触发仍只保留一份，候选内容由受控模板组成，绝不直接写入知识库。"""
        self.sent("private-id")
        with ThreadPoolExecutor(max_workers=4) as executor:
            rows = list(executor.map(lambda _: self.faq.capture("private-id", "agent"), range(4)))
        self.assertEqual(len({r["id"] for r in rows}), 1)
        self.assertEqual(rows[0]["status"], "pending")
        self.assertIn("PoE", rows[0]["article"]["title"])
        self.assertIn("budget", rows[0]["article"]["english_reply"])
        data = json.dumps(rows, ensure_ascii=False)
        for private in (
            "private-id",
            "PRIVATE",
            "SECRET",
            "Alice",
            "15912345678",
            "10.0.0.1",
            "@",
            "SN0000",
        ):
            self.assertNotIn(private, data)
        self.index.rebuild.assert_not_called()
        self.assertFalse(self.folder.exists())

    def test_ineligible_sources_and_explicit_manual_nomination(self):
        """无正向反馈的已投递邮件只可手动提名，投递异常、差评、推广邮件一律拒绝。"""
        self.sent("manual", code=None)
        self.assertIsNone(self.faq.capture("manual", "agent"))
        self.assertEqual(self.faq.capture("manual", "agent", manual=True)["status"], "pending")
        self.sent("uncertain", delivery="uncertain")
        self.sent("bad", code="incorrect")
        self.sent("promo", sender="notification@facebookmail.com", code=None)
        for key in ("missing", "uncertain", "bad", "promo"):
            self.assertIsNone(self.faq.capture(key, "agent", manual=True))

    def test_closed_ticket_rechecks_resolution_on_publication(self):
        """仅提取结案时的技术动作，重开后原候选不能发布。"""
        self.db.mark_processed("ticket", "PoE 摄像头无供电", "abc@example.org", status="escalated")
        self.assertIsNone(self.faq.capture("ticket", "agent", manual=True))
        self.tickets.update_ticket("ticket", action="claim", actor="agent", version=0)
        self.tickets.update_ticket(
            "ticket", action="resolve", actor="agent", version=1, note="PRIVATE_NOTE 更换网线后恢复"
        )
        row = self.faq.capture("ticket", "agent")
        self.assertIn("网线", str(row["article"]["general_steps"]))
        self.assertNotIn("PRIVATE_NOTE", str(row))
        self.tickets.update_ticket(
            "ticket", action="reopen", actor="agent", version=2, note="仍有问题"
        )
        with self.assertRaises(FaqConflict):
            self.faq.review(
                row["id"], "publish", 1, "agent", article=row["article"], confirmed=True
            )
        self.index.rebuild.assert_not_called()

    def test_publish_requires_confirmation_rejects_duplicates_and_preserves_failed_draft(self):
        """发布要求人工确认和版本一致，索引异常时可重试，同问题只能发布一次。"""
        self.sent()
        row = self.faq.capture("mail", "agent")
        key = row["id"]
        article = {**row["article"], "title": "PoE 供电排查"}
        saved = self.faq.review(key, "save", 1, "agent", article=article)
        self.assertEqual(saved["version"], 2)
        with self.assertRaises(FaqConflict):
            self.faq.review(key, "reject", 1, "agent")
        with self.assertRaises(ValueError):
            self.faq.review(key, "publish", 2, "agent", article=article)
        self.index.rebuild.side_effect = [SimpleNamespace(errors=["bad"]), None]
        with self.assertRaises(RuntimeError):
            self.faq.review(key, "publish", 2, "agent", article=article, confirmed=True)
        self.assertFalse(list(self.folder.glob("*.md")))
        self.index.rebuild.side_effect = self.rebuild
        retry = self.faq.list_candidates()["items"][0]
        self.assertEqual(retry["article"], article)
        done = self.faq.review(
            key, "publish", retry["version"], "agent", article=article, confirmed=True
        )
        self.assertEqual(done["status"], "published")
        published = (self.folder / done["filename"]).read_text(encoding="utf-8")
        self.assertIn(article["title"], published)
        self.assertNotIn("PRIVATE", published)
        self.sent("duplicate")
        dup = self.faq.capture("duplicate", "agent")
        with self.assertRaises(FaqConflict):
            self.faq.review(
                dup["id"], "publish", 1, "agent", article=dup["article"], confirmed=True
            )
        self.assertEqual(len(list(self.folder.glob("*.md"))), 1)

    def test_feedback_downgrade_and_unsafe_edits(self):
        """阻止注入隐藏字段、客户标识或把已改为差评的案例入库。"""
        self.sent()
        row = self.faq.capture("mail", "agent")
        for change in (
            {"comment": "secret"},
            {"title": "a@b.com"},
            {"english_reply": "token=secret"},
            {"keywords": "10.0.0.1"},
            {"english_reply": "https://private.example.org"},
        ):
            with self.assertRaises(ValueError):
                self.faq.review(row["id"], "save", 1, "agent", article={**row["article"], **change})
        self.feedback.save(
            "mail", status="replied", code="incorrect", actor="staff", version=1, note=""
        )
        with self.assertRaises(FaqConflict):
            self.faq.review(
                row["id"], "publish", 1, "agent", article=row["article"], confirmed=True
            )
        self.assertEqual(self.faq.review(row["id"], "reject", 1, "agent")["status"], "rejected")
        self.index.rebuild.assert_not_called()

    def test_existing_structured_question_and_deleted_file(self):
        """普通表单创建的知识同样参与去重，移除文件后不会永久阻止其他候选。"""
        self.sent()
        row = self.faq.capture("mail", "agent")
        knowledge = {**row["article"], "question_id": "KB-0123", "title": "先前录入的标题"}
        knowledge["standard_question"] = knowledge["standard_question"].replace("？", " ?")
        existing = self.knowledge.save_article(knowledge)
        with self.assertRaises(FaqConflict):
            self.faq.review(
                row["id"], "publish", 1, "agent", article=row["article"], confirmed=True
            )
        self.index.rebuild.assert_called_once()
        self.assertEqual(
            self.knowledge.read_article(existing["filename"])["article"]["title"],
            knowledge["title"],
        )
        self.knowledge.delete([existing["filename"]])
        candidate = self.faq.list_candidates()["items"][0]
        done = self.faq.review(
            row["id"],
            "publish",
            candidate["version"],
            "agent",
            article=row["article"],
            confirmed=True,
        )
        self.assertEqual(done["status"], "published")
        self.knowledge.delete([done["filename"]])
        self.sent("replacement")
        other = self.faq.capture("replacement", "agent")
        done = self.faq.review(
            other["id"], "publish", 1, "agent", article=other["article"], confirmed=True
        )
        self.assertEqual(done["status"], "published")

    def test_source_deletion_cleans_pending_but_preserves_published_knowledge(self):
        """删除原件会移除待审候选，已发布的匿名知识和审核记录仍可用。"""
        self.sent("pending")
        self.sent("published")
        self.faq.capture("pending", "agent")
        row = self.faq.capture("published", "agent")
        done = self.faq.review(
            row["id"], "publish", 1, "agent", article=row["article"], confirmed=True
        )
        self.db.delete_emails(["pending", "published"])
        self.assertEqual(self.faq.list_candidates()["total"], 0)
        self.assertEqual(self.faq.list_candidates("published")["total"], 1)
        self.assertTrue((self.folder / done["filename"]).is_file())
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(message_id) FROM faq_candidates").fetchone()[0], 0
        )

    def session(self):
        """为当前临时库建立已认证客户端，并核实匿名访问受限。"""
        app = create_app(
            agent=SimpleNamespace(db=self.db, sender=Mock()),
            knowledge_service=self.knowledge,
            testing=True,
        )
        client = app.test_client()
        url = "/api/faq-candidates"
        self.assertEqual(client.get(url).status_code, 401)
        password = "LocalFeedback2026!"
        auth = client.post(
            "/api/auth/setup",
            json={"username": "staff", "password": password, "confirm_password": password},
        )
        headers = {"X-CSRF-Token": auth.get_json()["csrf_token"]}
        return client, headers, url

    def test_http_events_trigger_capture_only_after_success(self):
        """人工好评与结案均触发提取，提取异常不能撤销已保存的业务操作。"""
        client, headers, url = self.session()
        for suffix in ("ok", "fail"):
            self.sent(suffix, code=None)
            self.db.mark_processed(
                "ticket-" + suffix, "PoE 故障", "abc@example.org", status="escalated"
            )
            self.tickets.update_ticket("ticket-" + suffix, action="claim", actor="staff", version=0)
            service = client.application.extensions["services"].faq
            with patch.object(service, "capture", wraps=service.capture) as capture:
                if suffix == "fail":
                    capture.side_effect = RuntimeError("PRIVATE")
                feedback = {
                    "message_id": suffix,
                    "status": "replied",
                    "version": 0,
                    "code": "correct",
                }
                self.assertEqual(
                    client.post("/api/feedback", json=feedback, headers=headers).status_code, 200
                )
                self.assertEqual(
                    client.post("/api/feedback", json=feedback, headers=headers).status_code, 409
                )
                self.assertEqual(self.feedback.get(suffix)["current"]["code"], "correct")
                response = client.post(
                    "/api/tickets/actions",
                    query_string={"message_id": "ticket-" + suffix},
                    headers=headers,
                    json={"action": "resolve", "version": 1, "note": "更换网线后恢复"},
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.tickets.get_ticket("ticket-" + suffix)["status"], "resolved")
                self.assertEqual(capture.call_count, 2)
        rows = client.get(url).get_json()["items"]
        self.assertEqual([r["origin"] for r in rows], ["resolved", "feedback"])
        self.index.rebuild.assert_not_called()

    def test_http_availability_save_and_publish(self):
        """查询资格不触发提名，发布需复核本次版本并勾选确认。"""
        self.sent(code=None)
        client, headers, url = self.session()
        payload = {"message_id": "mail"}
        self.assertEqual(
            client.get(url + "/availability", query_string=payload).get_json(),
            {"eligible": True, "status": ""},
        )
        self.assertEqual(client.get(url).get_json()["total"], 0)
        row = client.post(url + "/capture", headers=headers, json=payload).get_json()
        endpoint = f"{url}/{row['id']}"
        changes = {"article": {**row["article"], "title": "复核后的问题"}, "version": 1}
        self.assertEqual(
            client.post(endpoint + "/save", headers=headers, json=changes).status_code, 200
        )
        for confirmed, code in (("true", 400), (False, 400), (True, 200)):
            result = client.post(
                endpoint + "/publish",
                headers=headers,
                json={**changes, "version": 2, "confirmed": confirmed},
            )
            self.assertEqual(result.status_code, code)
        self.assertEqual(
            client.get(url + "/availability", query_string=payload).get_json()["status"],
            "published",
        )
        self.assertEqual(
            client.get(url, query_string={"status": "published"}).get_json()["total"], 1
        )
        self.index.rebuild.assert_called_once()

    def test_origin_link_requires_authentication_and_current_evidence(self):
        """仅在主动核对时跳转到原件，编号不能改变跳转目标，凭证失效后停止导航。"""
        key = "private/id+case@example.org"
        self.sent(key)
        client, headers, url = self.session()
        row = client.post(url + "/capture", headers=headers, json={"message_id": key}).get_json()
        self.assertNotIn(key, str(row))
        path = f"{url}/{row['id']}/source"
        self.assertEqual(client.application.test_client().get(path).status_code, 401)
        result = client.get(path)
        self.assertEqual(result.status_code, 302)
        self.assertEqual(result.location, "/mails/private%2Fid%2Bcase%40example.org")
        self.assertIn("no-store", result.headers["Cache-Control"])
        self.feedback.save(
            key, status="replied", code="incorrect", actor="staff", version=1, note=""
        )
        self.assertEqual(client.get(path).status_code, 404)

    def test_authenticated_api_prevents_forged_actor_and_double_rejection(self):
        """接口验证身份、CSRF、请求结构与版本，拒绝的候选不会再次进入待复核。"""
        self.sent(code=None)
        client, headers, url = self.session()
        payload = {"message_id": "mail"}
        self.assertEqual(client.post(url + "/capture", json=payload).status_code, 403)
        self.assertEqual(
            client.post(
                url + "/capture", headers=headers, json={**payload, "actor": "bad"}
            ).status_code,
            400,
        )
        result = client.post(url + "/capture", headers=headers, json=payload)
        self.assertIn("no-store", result.headers["Cache-Control"])
        row = result.get_json()
        self.assertEqual(client.get(url).get_json()["items"], [row])
        endpoint = f"{url}/{row['id']}/reject"
        self.assertEqual(
            client.post(endpoint, headers=headers, json={"version": True}).status_code, 400
        )
        self.assertEqual(
            client.post(endpoint, headers=headers, json={"version": 1}).status_code, 200
        )
        self.assertEqual(
            client.post(endpoint, headers=headers, json={"version": 1}).status_code, 409
        )
        self.assertFalse(client.get(url).get_json()["items"])
        self.assertEqual(
            client.post(url + "/capture", headers=headers, json=payload).get_json()["status"],
            "rejected",
        )
