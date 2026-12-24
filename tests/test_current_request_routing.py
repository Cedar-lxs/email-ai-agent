"""验证本次技术诉求与历史内容分离，起草和投递执行各自的检查。"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.email_service import EmailAgent
from email_agent.domain import mail_routing as routing
from email_agent.domain.models import IntentResult, KnowledgeHit, ParsedEmail
from email_agent.infrastructure.database import EmailDB


class CurrentRequestRoutingTests(unittest.TestCase):
    """覆盖已购背景、真实商务诉求、引用中的旧内容和混合风险。"""

    def test_completed_purchase_with_technical_question_can_be_drafted(self):
        """已明确购买过的产品仍可提供安装、配置和故障排查草稿。"""
        for text in (
            "I purchased a GS108. How do I configure VLAN?",
            "I have purchased a managed switch. Please explain how to access its web interface.",
            "买了交换机，如何进入管理页面？",
            "We recently purchased your switch and it stopped working.",
            "I have already purchased this device. No power on port 1.",
            "The switch I purchased last month has no link.",
            "I've purchased two switches. Can you help me set up VLANs?",
            "I bought this switch last week. It cannot connect to the internet.",
            "I purchased a GPS208. Can I use port mirroring?",
            "I purchased a GS108. If I add a port, how do I configure VLAN?",
            "We purchased this switch. Does it support PoE?",
            "I purchased an Ethernet switch and it does not work.",
            "I purchased a switch. How do I configure another switch on the same VLAN?",
            "Can I connect more switches to port 8?",
            "我上个月购买的交换机，如何设置 VLAN？",
            "我已经购买了 GS108，插上网线后无法上网。",
            "我们之前采购了一批交换机，有两台不通电。",
            "我买了你们的设备，如何安装？",
            "之前购买了交换机，如果设备掉线怎么办？",
            "上个月购买的交换机是否支持端口镜像？",
            "我上周购买了设备，收货后无法启动。",
        ):
            with self.subTest(text=text):
                self.assertFalse(routing.requires_direct_handoff(text))

    def test_prior_purchase_alone_in_old_message_does_not_define_new_intent(self):
        """旧邮件仅有已购背景时，按本轮反馈分类，不能用旧词直接跳过检索。"""
        text = "Thanks for the instructions. I'll try these steps.\n> I purchased a switch."
        self.assertFalse(routing.requires_direct_handoff(text))
        self.assertTrue(routing.requires_manual_review(text))
        self.assertTrue(routing.requires_direct_handoff("> I purchased a switch."))
        self.assertTrue(routing.requires_direct_handoff("I purchased a switch.\n> Old message"))
        self.assertTrue(routing.requires_direct_handoff("Please check.\n> I want a refund."))

    def test_commercial_requests_dangerous_actions_and_uncertainty_stay_manual(self):
        """单纯陈述购买、二次采购、混合需求和高风险操作不可通过放宽规则。"""
        for text in (
            "I purchased a GS108.",
            "I purchased a switch. No link. Please send 100 more units.",
            "I purchased a GS108. The device is offline. Can I get one more unit?",
            "I purchased a GS108. No link and no delivery yet.",
            "I want to purchase 100 switches. How do I configure VLAN?",
            "If I purchased a GS108, how would I configure VLAN?",
            "I purchased one. No link. Please send a quote for another 20.",
            "I purchased a switch. No power, can I get a refund?",
            "I purchased this switch. No link. Is this covered under warranty?",
            "I purchased a switch. No link. Please reset the device.",
            "No link. Can I buy a replacement device?",
            "我上周购买了交换机，无法上网，还要购买一台。",
            "我已购买 GS108，如何配置 VLAN？同时需要发票。",
            "已购买设备不通电，请退款。",
            "我购买的交换机掉线，如何升级固件？",
            "请问如何购买交换机，VLAN 如何设置？",
            "我准备购买的交换机是否支持 VLAN 配置？",
            "我已经购买了交换机，但无法收货。",
            "我之前购买了交换机，如何设置 VLAN？还需开票。",
            "交换机无法上网，想买另一台。",
            "How do I configure VLAN?\n> I purchased a GS108\nCan you send a quote?",
            "How do I configure VLAN?\nOn Tuesday, Support wrote:\n> Old reply\nI want a refund.",
            "Please handle this.\n-----Original Message-----\nI need a refund.",
            "> I want a refund.",
        ):
            with self.subTest(text=text):
                self.assertTrue(routing.requires_direct_handoff(text))

    def test_quote_markers_preserve_current_request_and_full_delivery_guard(self):
        """历史引用不阻断技术起草，完整原文仍阻止自动投递。"""
        request = "How do I configure VLAN?"
        for history in (
            "> I purchased a different switch.",
            "On Monday, Support wrote:\n> Please provide an invoice.",
            "On Tuesday, June 2, 2026, Support wrote:\nI requested a refund.",
            "-----Original Message-----\nPlease reset the device.",
            "-----原始邮件-----\n设备价格是多少？",
            "在 2026年2月1日，客服 写道：\n请提供购买凭证。",
            "From: Sales <sales@example.org>\nSent: Monday\nSubject: Need a quote",
            "发件人：售后\n发送时间：昨天\n主题：退款",
        ):
            with self.subTest(history=history):
                text = request + "\r\n\r\n" + history
                self.assertEqual(routing.current_request_body(text), request)
                self.assertFalse(routing.requires_direct_handoff(text))
                self.assertTrue(routing.requires_manual_review(text))

    def test_inline_replies_are_preserved_and_quote_only_falls_back(self):
        """交错的逐行答复保留客户原话，全文是引用时不得返回空白内容。"""
        text = "> Prior question\nNo link.\n> Another question\nPlease replace it."
        self.assertEqual(routing.current_request_body(text), "No link.\nPlease replace it.")
        for text in (
            "> Please refund.",
            "-----Original Message-----\nNo link.",
            "From: port 1\nTo: port 2",
        ):
            with self.subTest(text=text):
                self.assertEqual(routing.current_request_body(text), text)


class CurrentRequestWorkflowTests(unittest.IsolatedAsyncioTestCase):
    """使用内存数据库和模型替身验证实际分流，不访问邮箱或网络。"""

    def setUp(self):
        """设置明确允许技术自动回复的测试环境，验证额外的人工审核屏障。"""
        agent = EmailAgent.__new__(EmailAgent)
        agent.db = EmailDB(":memory:")
        self.addCleanup(agent.db.conn.close)
        agent.db.set_setting("workflow_mode", "full_auto")
        agent.config = {
            "mail": {"account": "support@example.org"},
            "workflow": {
                "mode": "full_auto",
                "auto_reply_types": ["安装配置"],
                "always_human_types": ["业务问题"],
            },
        }
        agent.mode = "full_auto"
        agent.logger = Mock()
        agent.web_search_config = {"allowed_intents": ["安装配置"]}
        agent.sender = Mock()
        agent.sender.save_draft.return_value = "draft.eml"
        agent.draft_dir = "unused"
        agent.delivery = Mock()
        agent.top_k = 3
        agent.kb = agent.retriever = SimpleNamespace(
            store=SimpleNamespace(_identifiers=Mock(return_value=[])),
            retrieve=Mock(return_value=[KnowledgeHit("VLAN setup", "manual.md", "VLAN", 0.95)]),
        )
        intent = IntentResult("安装配置", "neutral", "low", "VLAN", [], False)
        translated = {"subject": "配置", "body": "请问如何配置 VLAN？", "keywords": []}
        agent.ai = SimpleNamespace(
            analyze_intent_async=AsyncMock(return_value=intent),
            analyze_intent=Mock(return_value=intent),
            translate_for_retrieval_async=AsyncMock(return_value=translated),
            translate_for_retrieval=Mock(return_value=translated),
            generate_reply_async=AsyncMock(return_value="See VLAN settings."),
            generate_reply=Mock(return_value="See VLAN settings."),
        )
        self.agent = agent  # 两种处理入口均使用独立的模拟投递服务。

    async def test_original_mail_is_retained_but_only_current_text_is_analyzed(self):
        """验证同步和异步入口使用当前问题，并且原件风险始终阻止自动发送。"""
        for suffix, current, quoted in (
            ("", "I purchased a GS108. How can I configure VLAN?", ""),
            ("_async", "How can I configure VLAN?", "\n> I purchased an old GS116."),
        ):
            with self.subTest(entry=suffix):
                mail = ParsedEmail(
                    "mail" + suffix, "VLAN", "buyer@example.org", "", current + quoted, "", ""
                )
                if suffix:
                    await self.agent._process_email_async(mail)
                else:
                    self.agent._process_email(mail)
                row = self.agent.db.get_email(mail.message_id)
                self.assertEqual(row["status"], "draft_ready")
                self.assertEqual(row["original_body"], current + quoted)
                trace = self.agent.db.parse_decision_trace(row)
                self.assertIn("business_or_high_risk", trace["blocking_reasons"])
                for stage in ("analyze_intent", "translate_for_retrieval", "generate_reply"):
                    call = getattr(self.agent.ai, stage + suffix).call_args
                    self.assertEqual(call.args[1], current)
                sources = self.agent.kb.store._identifiers.call_args.args[0]
                self.assertNotIn("GS116", sources)
        self.agent.delivery.prepare_reply.assert_not_called()
        self.agent.delivery.send_prepared.assert_not_called()
