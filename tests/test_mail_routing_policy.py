"""客户原文中的业务诉求和高风险操作应先于技术分类进行分流。"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.email_service import EmailAgent
from email_agent.domain.mail_routing import reply_requires_manual_review
from email_agent.domain.models import IntentResult, KnowledgeHit, ParsedEmail, RetrievalQuery
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.llm import AIProcessor
from email_agent.infrastructure.mail_sender import SmtpDeliveryResult, SmtpOutcome


class MailRoutingPolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.agent = EmailAgent.__new__(EmailAgent)
        self.agent.config = {
            "mail": {"account": "support@example.test"},
            "workflow": {
                "mode": "full_auto",
                "auto_reply_types": ["网络连接", "软件固件", "故障排查"],
                "always_human_types": ["业务问题"],
            },
        }
        self.agent.mode = "full_auto"
        self.agent.web_search_config = {
            "allowed_intents": ["网络连接", "故障排查", "其他技术问题"],
            "auto_send_low_risk": True,
        }
        self.agent.web_search = SimpleNamespace(available=True)

    def test_mixed_business_requests_override_technical_classification(self):
        for text in (
            "Offline, can I get a refund?",
            "Unable to connect. Can I return this switch?",
            "No link, I'd like to request a return.",
            "How do I get my money back?",
            "Can I send it back?",
            "No link. How much is the GS105?",
            "GS105 offline. Order AB-12345 is still pending.",
            "It is offline. What's the unit price for ten switches?",
            "No link. Please send me a quotation.",
            "设备连不上，顺便查一下订单进度。",
            "交换机不通，维修费用谁承担？",
            "The link is down. What are the repair fees?",
            "No link. We intend to take legal action.",
            "网络不通，可能会有法律纠纷。",
            "设备离线，需要refund或者换货。",
            "交换机离线，能开具发票吗？",
        ):
            for needs_human in (True, False):
                with self.subTest(text=text, needs_human=needs_human):
                    intent = IntentResult("网络连接", "neutral", "low", "", [], needs_human)
                    self.assertTrue(self.agent._needs_human(intent, text))
                    self.assertFalse(self.agent._can_use_web_search(intent, RetrievalQuery(text)))

    def test_risky_actions_cannot_be_cleared_by_the_model(self):
        intent = IntentResult("故障排查", "neutral", "low", "", [], False)
        for text in (
            "How do I factory-reset my device?",
            "How do I restore the switch to factory settings?",
            "Please tell me how to upgrade the firmware.",
            "Is a firmware update available?",
            "Can I erase all settings?",
            "How do I power cycle this unit?",
            "Should I turn off the power?",
            "请问如何恢复出厂设置？",
            "请提供固件升级步骤。",
            "如何更新设备固件？",
            "是否要断电拆机？",
            "如何清空配置？",
        ):
            with self.subTest(text=text):
                self.assertTrue(self.agent._needs_human(intent, text))
                self.assertFalse(self.agent._can_use_web_search(intent, RetrievalQuery(text)))

    def test_firmware_installation_in_customer_text_or_generated_advice_needs_review(self):
        intent = IntentResult("故障排查", "neutral", "low", "", [], False)
        for text in (
            "Please upload the firmware file to the switch.",
            "Flash the P3811 V6.71 image.",
            "请上传固件包并点击安装。",
            "Installing the attached firmware package may help.",
            "How do I upload the latest FW to the switch?",
            "Firmware upload failed at 50%.",
            "Upload P3811_V6.71.BIN, then click Apply.",
            "Upload the image P3811.bin to the switch.",
            "Please flash the attached .bin file.",
            "请安装 P3811 的新固件包。",
            "请将固件文件上传到设备。",
            "请把 P3811_V6.71.bin 写入设备。",
            "请将 P3811.bin 文件上传到设备。",
            "请刷入 P3811 V6.71 镜像。",
            "请烧录附件中的固件。",
            "请导入附件中的 P3811．ＢＩＮ 文件。",
            "Select the firmware file and click Upload.",
        ):
            with self.subTest(text=text):
                self.assertTrue(self.agent._needs_human(intent, text))
                self.assertFalse(self.agent._can_use_web_search(intent, RetrievalQuery(text)))
                self.assertTrue(reply_requires_manual_review(intent, text))
                self.assertTrue(reply_requires_manual_review(intent, attachment_texts=[text]))

    def test_version_checks_and_ordinary_uploads_remain_low_risk(self):
        intent = IntentResult("故障排查", "neutral", "low", "", [], False)
        for text in (
            "How do I check the currently installed firmware version?",
            "Please upload a screenshot of the firmware version.",
            "Upload an image of the current firmware status page.",
            "Upload firmware.jpg or the P3811.bin.txt log.",
            "Please upload a photo of the switch and the log file.",
            "Upload the image of the P3811 label.",
            "The LEDs flash. Please upload an image.",
            "Please upload diagnostics.txt and check the current firmware.",
            "Which firmware version is shown on the status page?",
            "请上传固件版本截图。",
            "请上传固件版本的截图。",
            "请上传截图以检查当前固件版本。",
            "如何查看已安装的固件版本号？",
            "如何查看安装的固件版本？",
            "请上传图片和普通配置文件。",
            "指示灯闪烁，请上传设备照片。",
            "The filename is P3811.bin. Where do I check the current version?",
        ):
            with self.subTest(text=text):
                self.assertFalse(self.agent._needs_human(intent, text))
                self.assertFalse(reply_requires_manual_review(intent, text))

    def test_technical_terms_and_model_names_do_not_force_escalation(self):
        for text in (
            "What is the PoE power budget of the GPOE208?",
            "How much does each PoE port supply?",
            "How much is the PoE budget of a GS105?",
            "How do I check the current firmware version?",
            "GS105 支持多少瓦的 PoE 供电？",
            "如何查看当前固件版本号？",
            "What does the return code mean? In order to connect, which port is first?",
            "What is the boot order of the recorder?",
            "Can the API return the link status?",
            "Can I change the order of the ports?",
            "The device returns an error when a client joins.",
            "The switch gives a return code of 7.",
        ):
            with self.subTest(text=text):
                intent = IntentResult("其他", "neutral", "low", "设备技术咨询", [], True)
                normalized = self.agent._normalize_intent(intent, text)
                self.assertEqual(normalized.intent, "其他技术问题")
                self.assertFalse(self.agent._needs_human(normalized, text))

    async def test_failed_intent_parsing_cannot_be_promoted_to_low_risk(self):
        # 真实解析器在 JSON 修复失败或缺少分类时会返回“其他”。
        processor = AIProcessor.__new__(AIProcessor)
        for response in ("invalid JSON", "{}"):
            with self.subTest(response=response):
                processor._call_llm_async = AsyncMock(return_value=response)
                intent = await processor.analyze_intent_async("Offline", "No link")
                intent = self.agent._normalize_intent(intent, "Offline\nNo link")
                self.assertTrue(self.agent._needs_human(intent, "Offline\nNo link"))
                self.assertFalse(self.agent._can_use_web_search(intent, RetrievalQuery("No link")))

    async def test_risk_escalates_before_a_confident_local_hit_can_trigger_delivery(self):
        agent = self.agent
        agent.db = EmailDB(":memory:")
        self.addCleanup(agent.db.conn.close)
        agent.logger = Mock()
        agent.top_k = 3
        agent.retriever = agent.kb = SimpleNamespace(
            store=SimpleNamespace(_identifiers=lambda _: []),
            retrieve=lambda *_: [KnowledgeHit("Check the cable.", "faq.md", "network", 0.95)],
        )
        translated = {"subject": "设备离线", "body": "无法连接", "keywords": []}
        agent.ai = SimpleNamespace(
            analyze_intent_async=AsyncMock(
                return_value=IntentResult("网络连接", "neutral", "low", "", [], True)
            ),
            analyze_intent=Mock(
                return_value=IntentResult("软件固件", "neutral", "low", "", [], False)
            ),
            translate_for_retrieval_async=AsyncMock(return_value=translated),
            translate_for_retrieval=Mock(return_value=translated),
            generate_reply_async=AsyncMock(return_value="Check the cable."),
            generate_reply=Mock(return_value="Check the cable."),
        )
        agent.sender = Mock()
        agent.delivery = SimpleNamespace(
            prepare_reply=Mock(return_value="d1"),
            send_prepared=Mock(return_value=SmtpDeliveryResult(SmtpOutcome.ACCEPTED)),
        )
        for key, subject, body in (
            ("async", "Refund request", "My switch cannot connect."),
            ("sync", "设备离线", "请告诉我如何升级固件并恢复出厂设置。"),
        ):
            with self.subTest(entry=key):
                mail = ParsedEmail(key, subject, "user@example.test", "", body, "", "")
                if key == "async":
                    await agent._process_email_async(mail, job_id="queue1")
                else:
                    agent._process_email(mail)
                row = agent.db.get_email(key)
                self.assertEqual(row["status"], "escalated")
                trace = agent.db.parse_decision_trace(row)
                self.assertIn("business_or_high_risk", trace["blocking_reasons"])
        agent.delivery.prepare_reply.assert_not_called()
        agent.delivery.send_prepared.assert_not_called()

    async def test_only_boolean_false_can_clear_the_model_review_flag(self):
        processor = AIProcessor.__new__(AIProcessor)
        for field, expected in (
            ("", True),
            (', "needs_human": null', True),
            (', "needs_human": "false"', True),
            (', "needs_human": false', False),
        ):
            with self.subTest(field=field):
                response = '{"intent": "网络连接"' + field + "}"
                processor._call_llm = Mock(return_value=response)
                processor._call_llm_async = AsyncMock(return_value=response)
                sync = processor.analyze_intent("Offline", "No link")
                async_result = await processor.analyze_intent_async("Offline", "No link")
                self.assertIs(sync.needs_human, expected)
                self.assertIs(async_result.needs_human, expected)
