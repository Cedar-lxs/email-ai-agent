"""自动发信前必须检查完整附件、有效分类和最终回复。所有依赖使用临时数据。"""

import json
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from docx import Document
from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.email_service import EmailAgent
from email_agent.domain.models import EmailAttachment, IntentResult, KnowledgeHit, ParsedEmail
from email_agent.infrastructure.attachment_storage import AttachmentStorage
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.llm import AIProcessor
from email_agent.infrastructure.mail_sender import MailSender, SmtpDeliveryResult, SmtpOutcome


class AutoSendGuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        agent = EmailAgent.__new__(EmailAgent)
        self.agent = agent
        agent.db = EmailDB(str(root / "mail.db"))
        self.addCleanup(agent.db.conn.close)
        agent.logger = Mock()
        agent.config = {
            "mail": {"account": "support@example.org"},
            "workflow": {
                "mode": "full_auto",
                "auto_reply_types": ["网络连接", "其他技术问题"],
                "always_human_types": ["业务问题"],
            },
        }
        agent.mode = "full_auto"
        agent.web_search_config = {"allowed_intents": ["网络连接", "其他技术问题"]}
        agent.attachment_storage = AttachmentStorage(root / "attachments")
        agent.draft_dir = str(root / "drafts")
        agent.sender = MailSender("smtp.test", 465, "support@example.org", "test")
        agent.delivery = SimpleNamespace(
            prepare_reply=Mock(return_value="d1"),
            send_prepared=Mock(return_value=SmtpDeliveryResult(SmtpOutcome.ACCEPTED)),
        )
        agent.top_k = 3
        agent.kb = agent.retriever = SimpleNamespace(
            store=SimpleNamespace(_identifiers=lambda text: []),
            retrieve=lambda *_: [KnowledgeHit("Check the link.", "manual", "A", 0.9)],
        )
        intent = IntentResult("网络连接", "neutral", "low", "Offline", [], False)
        translation = {"subject": "离线", "body": "网络中断", "keywords": []}
        agent.ai = SimpleNamespace(
            analyze_intent=Mock(return_value=intent),
            analyze_intent_async=AsyncMock(return_value=intent),
            translate_for_retrieval=Mock(return_value=translation),
            translate_for_retrieval_async=AsyncMock(return_value=translation),
            generate_reply=Mock(return_value="Check the cable."),
            generate_reply_async=AsyncMock(return_value="Check the cable."),
        )

    @staticmethod
    def mail(key, *attachments):
        mail = ParsedEmail(key, "No link", "user@example.org", "", "Offline", "", "")
        mail.attachments = list(attachments)
        return mail

    @staticmethod
    def text(key, data):
        return EmailAttachment(key, key + ".txt", "text/plain", "attachment", data=data)

    def assert_held(self, key, reason):
        row = self.agent.db.get_email(key)
        self.assertEqual(row["status"], "draft_ready")
        self.assertIn(reason, self.agent.db.parse_decision_trace(row)["blocking_reasons"])
        self.agent.delivery.prepare_reply.assert_not_called()

    async def test_refund_in_second_attachment_is_checked_outside_the_prompt_budget(self):
        report = self.text("log", b"A" * 12000)
        refund = self.text("case", b"I request a refund.")
        await self.agent._process_email_async(self.mail("async", report, refund))
        self.assert_held("async", "business_or_high_risk")
        self.agent._process_email(self.mail("sync", report, refund))
        self.assert_held("sync", "business_or_high_risk")
        await self.agent._process_email_async(self.mail("reverse", refund, report))
        self.assert_held("reverse", "business_or_high_risk")

    async def test_incomplete_or_unreadable_attachment_never_authorizes_auto_send(self):
        for item in (
            self.text("long", b"A" * 12000 + b" refund"),
            self.text("empty", b" \n"),
            self.text("bad", b"link \xff"),
            EmailAttachment("zip", "details.zip", "application/zip", "attachment", data=b"data"),
        ):
            with self.subTest(key=item.attachment_id):
                await self.agent._process_email_async(self.mail(item.attachment_id, item))
                self.assert_held(item.attachment_id, "attachment_processing_error")

    async def test_combined_context_overflow_holds_otherwise_safe_attachments(self):
        mail = self.mail("many", self.text("one", b"A" * 7500), self.text("two", b"B" * 7500))
        await self.agent._process_email_async(mail)
        self.assert_held("many", "attachment_processing_error")
        prompt = self.agent.ai.generate_reply_async.call_args.kwargs["attachment_context"]
        self.assertLessEqual(len(prompt), 12000)

    async def test_missing_intent_with_summary_cannot_promote_itself_to_technical(self):
        ai = AIProcessor({})
        ai._call_llm_async = AsyncMock(return_value='{"summary":"Offline","needs_human":false}')
        self.agent.ai.analyze_intent_async = ai.analyze_intent_async
        await self.agent._process_email_async(self.mail("invalid"))
        self.assertEqual(self.agent.db.get_email("invalid")["status"], "escalated")
        self.agent.delivery.prepare_reply.assert_not_called()

    async def test_missing_urgency_or_sentiment_must_not_default_to_low_risk(self):
        ai = AIProcessor({})
        self.agent.ai.analyze_intent_async = ai.analyze_intent_async
        for key in ("urgency", "sentiment"):
            with self.subTest(key=key):
                fields = {
                    "intent": "网络连接",
                    "urgency": "low",
                    "sentiment": "neutral",
                    "needs_human": False,
                }
                del fields[key]
                ai._call_llm_async = AsyncMock(return_value=json.dumps(fields))
                await self.agent._process_email_async(self.mail(key))
                self.assert_held(key, "business_or_high_risk")

    async def test_refund_in_docx_table_is_reviewed_even_if_body_is_technical(self):
        doc = Document()
        doc.add_paragraph("No link")
        doc.add_table(1, 1).cell(0, 0).text = "I request a refund."
        stream = BytesIO()
        doc.save(stream)
        mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        attachment = EmailAttachment("a", "case.docx", mime, "attachment", data=stream.getvalue())
        await self.agent._process_email_async(self.mail("table", attachment))
        self.assert_held("table", "business_or_high_risk")

    async def test_excel_sheet_title_without_data_is_not_usable_evidence(self):
        book = Workbook()
        stream = BytesIO()
        book.save(stream)
        book.close()
        mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        attachment = EmailAttachment("a", "case.xlsx", mime, "attachment", data=stream.getvalue())
        await self.agent._process_email_async(self.mail("empty-sheet", attachment))
        self.assert_held("empty-sheet", "attachment_processing_error")

    async def test_repeated_incomplete_output_escalates_before_delivery(self):
        ai = AIProcessor({})
        ai._call_llm_async = AsyncMock(return_value="Check the cable, and")
        self.agent.ai.generate_reply_async = ai.generate_reply_async
        with patch("email_agent.application.email_service.asyncio.sleep", new=AsyncMock()):
            await self.agent._process_email_async(self.mail("short"))
        row = self.agent.db.get_email("short")
        self.assertEqual(row["status"], "escalated")
        trace = self.agent.db.parse_decision_trace(row)
        self.assertIn("reply_generation_failed", trace["blocking_reasons"])
        self.agent.delivery.prepare_reply.assert_not_called()

    async def test_complete_model_output_and_readable_attachment_still_allow_auto_reply(self):
        ai = AIProcessor({})
        data = {
            "intent": "网络连接",
            "urgency": "low",
            "sentiment": "neutral",
            "needs_human": False,
        }
        ai._call_llm_async = AsyncMock(return_value=json.dumps(data))
        self.agent.ai.analyze_intent_async = ai.analyze_intent_async
        await self.agent._process_email_async(self.mail("ok", self.text("report", b"No link.")))
        self.assertEqual(self.agent.db.get_email("ok")["status"], "replied")


class ModelOutputGuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ai = AIProcessor({})
        self.args = (
            "Offline",
            "No link",
            IntentResult("网络连接", "neutral", "low", "", [], False),
        )

    async def test_invalid_classification_or_metadata_requires_human_review(self):
        for invalid in (
            {"intent": None},
            {"intent": "未定义类别"},
            {"intent": []},
            {"urgency": "critical"},
            {"sentiment": "irritated"},
            {"keywords": "GS105"},
            {"keywords": [None]},
            {"summary": {}},
            {"source_language": []},
        ):
            with self.subTest(fields=invalid):
                result = json.dumps({"intent": "网络连接", "needs_human": False, **invalid})
                self.ai._call_llm = Mock(return_value=result)
                self.ai._call_llm_async = AsyncMock(return_value=result)
                self.assertTrue(self.ai.analyze_intent("Offline", "No link").needs_human)
                parsed = await self.ai.analyze_intent_async("Offline", "No link")
                self.assertTrue(parsed.needs_human)

    def test_empty_provider_result_falls_back_to_human_review(self):
        for payload in (
            {"choices": []},
            {"choices": [None]},
            {"choices": [{"finish_reason": "stop", "message": 2}]},
        ):
            with self.subTest(payload=payload):
                response = Mock(json=Mock(return_value=payload))
                with patch("email_agent.infrastructure.llm.httpx.post", return_value=response):
                    result = self.ai.analyze_intent("Offline", "No link")
                    self.assertTrue(result.needs_human)
                    self.assertEqual(result.intent, "其他")

    async def test_final_half_sentence_is_rejected_even_before_a_signature_or_after_rewrite(self):
        for first, last in (
            ("Check the cable, and", "Check the cable, and"),
            ("Check the cable, and", "Check the cable, and\n\nTechnical Support"),
            ("请检查网线。", "Please check the cable, then"),
        ):
            with self.subTest(last=last, mode="sync"):
                self.ai._call_llm = Mock(side_effect=[first, last])
                with self.assertRaises(ValueError):
                    self.ai.generate_reply(*self.args)
            with self.subTest(last=last, mode="async"):
                self.ai._call_llm_async = AsyncMock(side_effect=[first, last])
                with self.assertRaises(ValueError):
                    await self.ai.generate_reply_async(*self.args)

    @staticmethod
    def response(reason, text):
        choice = {"finish_reason": reason, "message": {"content": text}}
        return Mock(json=Mock(return_value={"choices": [choice]}))

    async def test_structured_deepseek_requests_and_retries_share_settings(self):
        """分类、检索译文、复核和重试均直接输出 JSON，不能消耗短字段预算去长推理。"""
        ai = AIProcessor({"provider": "deepseek", "model": "deepseek-v4-pro"})
        partial = self.response("length", '{"subject_zh":')
        ready = self.response(
            "stop",
            json.dumps(
                {"subject_zh": "注册", "body_zh": "未收到验证码", "technical_keywords": ["验证码"]}
            ),
        )
        with patch(
            "email_agent.infrastructure.llm.httpx.post", side_effect=[partial, ready]
        ) as post:
            sync = ai.translate_for_retrieval("Account", "Verification code missing")
        with patch("email_agent.infrastructure.llm.httpx.AsyncClient") as session:
            client = session.return_value.__aenter__.return_value
            client.post = AsyncMock(side_effect=[partial, ready])
            other = await ai.translate_for_retrieval_async("Account", "Verification code missing")
        self.assertEqual(sync, other)
        for calls in (post.call_args_list, client.post.call_args_list):
            bodies = [item.kwargs["json"] for item in calls]
            self.assertGreaterEqual(bodies[0]["max_tokens"], 1200)
            self.assertGreater(bodies[1]["max_tokens"], bodies[0]["max_tokens"])
            for payload in bodies:
                self.assertEqual(payload["thinking"], {"type": "disabled"})
                self.assertEqual(payload["response_format"], {"type": "json_object"})
        with patch(
            "email_agent.infrastructure.llm.httpx.post",
            return_value=self.response("stop", '{"intent":"故障排查","needs_human":true}'),
        ) as post:
            ai.analyze_intent("Account", "Verification code missing")
            ai.review_reply("question", "evidence", "reply")
        for item in post.call_args_list:
            self.assertEqual(item.kwargs["json"]["thinking"], {"type": "disabled"})

    async def test_structured_translation_rejects_wrong_field_types_without_coercing(self):
        """译文 JSON 即使语法正确，错误的空字段和关键词也不能直接进入本地检索。"""
        from email_agent.infrastructure.llm import TranslationFormatError

        for invalid in (
            {"technical_keywords": None},
            {"technical_keywords": "network"},
            {"body_zh": None},
        ):
            raw = json.dumps({"subject_zh": "网络故障", "body_zh": "无法连接", **invalid})
            with self.subTest(invalid=invalid):
                self.ai._call_llm = Mock(return_value=raw)
                self.ai._call_llm_async = AsyncMock(return_value=raw)
                with self.assertRaises(TranslationFormatError):
                    self.ai.translate_for_retrieval("Network", "Offline")
                with self.assertRaises(TranslationFormatError):
                    await self.ai.translate_for_retrieval_async("Network", "Offline")

    def test_plain_draft_and_other_providers_keep_their_original_protocol(self):
        """普通起草及其他兼容接口不能被强制切换到 DeepSeek 的 JSON 模式。"""
        with patch(
            "email_agent.infrastructure.llm.httpx.post",
            return_value=self.response("stop", "A full reply."),
        ) as post:
            AIProcessor({"provider": "deepseek", "model": "deepseek-v4-pro"}).generate_reply(
                *self.args
            )
            post.return_value = self.response("stop", '{"intent":"故障排查","needs_human":true}')
            AIProcessor({"provider": "openai", "model": "other"}).analyze_intent(
                "Account", "No code"
            )
        for item in post.call_args_list:
            self.assertNotIn("thinking", item.kwargs["json"])
            self.assertNotIn("response_format", item.kwargs["json"])

    async def test_length_with_partial_content_retries_and_accepts_only_complete_response(self):
        partial = self.response("length", "First step.")
        complete = self.response("stop", "Both steps.")
        with patch("email_agent.infrastructure.llm.httpx.post", return_value=complete):
            self.assertEqual(self.ai._completion_content(partial, [], 300), "Both steps.")
        client = SimpleNamespace(post=AsyncMock(return_value=complete))
        self.assertEqual(
            await self.ai._completion_content_async(partial, [], 300, client), "Both steps."
        )

    async def test_length_retry_must_not_return_a_second_truncated_answer(self):
        partial = self.response("length", "Incomplete.")
        with patch("email_agent.infrastructure.llm.httpx.post", return_value=partial):
            with self.assertRaises(ValueError):
                self.ai._completion_content(partial, [], 300)
        client = SimpleNamespace(post=AsyncMock(return_value=partial))
        with self.assertRaises(ValueError):
            await self.ai._completion_content_async(partial, [], 300, client)

    async def test_blocked_or_missing_stop_signal_does_not_authorize_output(self):
        for reason in ("content_filter", "tool_calls", None):
            with self.subTest(reason=reason):
                with self.assertRaises(ValueError):
                    self.ai._completion_content(self.response(reason, "Partial."), [], 300)
                with self.assertRaises(ValueError):
                    await self.ai._completion_content_async(
                        self.response(reason, "Partial."), [], 300, None
                    )

    def test_claude_stop_limit_does_not_allow_partial_body(self):
        result = {"stop_reason": "max_tokens", "content": [{"type": "text", "text": "Partial."}]}
        response = Mock(json=Mock(return_value=result))
        with patch("email_agent.infrastructure.llm.httpx.post", return_value=response):
            with self.assertRaises(ValueError):
                self.ai._call_claude([{"content": "sys"}, {"content": "user"}], 300)
