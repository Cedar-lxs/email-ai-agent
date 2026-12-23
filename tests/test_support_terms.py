import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.infrastructure.knowledge.loaders import KnowledgeBase
from email_agent.infrastructure.knowledge.support_terms import expand_support_query


class SupportTermsTests(unittest.TestCase):
    def test_offline_and_binding_intents_can_coexist(self):
        text = "Device not online. Add the device to display offline."
        result = expand_support_query(text)
        for term in ("设备离线", "云管理离线", "绑定设备"):
            self.assertIn(term, result)

    def test_accepts_different_link_failure_and_recovery_phrasings(self):
        for question in (
            "Switch port link stays down after reboot",
            "The Ethernet link won't come back up.",
            "No link on LAN ports",
            "Ports are not working",
            "The link is DOWN",
            "Port 5 fails to come up",
            "the switch link does not recover",
            "The LAN link is not coming back up",
            "网口不通",
            "交换机重启后端口无法恢复连接",
        ):
            with self.subTest(question=question):
                result = expand_support_query(question)
                self.assertIn("端口无反应", result)
                self.assertNotIn("无法开机", result)

    def test_adding_is_distinct_from_unbinding(self):
        for question in (
            "How can I add a device?",
            "ADD  A NEW SWITCH",
            "Adding my devices to the cloud",
            "Bind the device to my account",
            "如何添加交换机",
            "设备绑定",
        ):
            with self.subTest(question=question):
                result = expand_support_query(question)
                self.assertIn("绑定设备", result)
                self.assertNotIn("解绑设备", result)
        for question in ("Unbind the device", "解除绑定设备"):
            with self.subTest(question=question):
                result = expand_support_query(question)
                self.assertIn("解绑设备", result)
                self.assertNotIn("添加设备", result)

    def test_preserves_power_and_connectivity_distinctions(self):
        for question in ("My switch won’t power on", "设备不通电", "No power"):
            with self.subTest(question=question):
                self.assertIn("无法开机", expand_support_query(question))
        for question in ("No internet access", "无法上网", "Can’t connect"):
            with self.subTest(question=question):
                self.assertIn("网络不通", expand_support_query(question))
        for question in (
            "PoE is not working",
            "No power over Ethernet",
            "PoE ports have no power",
            "No power from the PoE ports",
            "PoE stopped powering my cameras",
            "PoE不供电",
            "POE 端口无法供电",
        ):
            with self.subTest(question=question):
                result = expand_support_query(question)
                self.assertIn("供电异常", result)
                self.assertNotIn("无法开机", result)

    def test_network_terminology_is_bilingual_without_inventing_faults(self):
        samples = (
            ("PoE power budget", "供电功率"),
            ("POE供电功率", "功率预算"),
            ("Configure VLANs on this switch", "VLAN划分"),
            ("虚拟局域网", "VLAN"),
            ("How do I set up port isolation?", "端口隔离"),
            ("link aggregation", "链路聚合"),
            ("enable loop prevention", "环路检测"),
            ("SFP transceivers", "光模块"),
            ("Auto-Negotiation", "自动协商"),
            ("LAN port speed", "端口速率"),
            ("端口协商", "协商速率"),
            ("Update the firmware", "固件升级"),
            ("factory reset", "恢复出厂设置"),
            ("forgot my password", "忘记密码"),
        )
        for question, expected in samples:
            with self.subTest(question=question):
                result = expand_support_query(question)
                self.assertIn(expected, result)
                self.assertNotIn("端口无反应", result)
                self.assertNotIn("不供电", result)

    def test_specific_phrases_do_not_match_inside_words_or_unrelated_issues(self):
        for question in (
            "",
            "Please send an invoice",
            "I need technical support not working hours.",
            "Link download speed",
            "transport failure",
            "A binding machine",
            "a poetry book",
            "the device is not offline",
            "This is an offline installer",
            "VLANsupply",
            "My switch port works normally after reboot",
            "Add a device-specific rule",
            "VLANQ100",
            "what is the tracking link?",
            "the app is in offline mode",
            "a download link for the invoice",
            "no need to reset",
            "Portland delivery update",
            "add the device-specific report",
        ):
            with self.subTest(question=question):
                self.assertEqual(expand_support_query(question), question)

    def test_preserves_original_identifiers_and_does_not_repeat_translated_terms(self):
        text = "GS-105: port failure; PORT FAILURE.\n端口故障。"
        result = expand_support_query(text)
        self.assertTrue(result.startswith(text + "\n"))
        self.assertEqual(result.count("端口无反应"), 1)
        self.assertEqual(result.count("端口故障"), 1)
        self.assertEqual(KnowledgeBase._identifiers(result), KnowledgeBase._identifiers(text))
        self.assertEqual(expand_support_query(result), result)
