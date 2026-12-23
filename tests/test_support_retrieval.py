import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.infrastructure.knowledge.hybrid import HybridKnowledgeRetriever
from email_agent.infrastructure.knowledge.support_terms import expand_support_query


class SupportRetrievalTests(unittest.TestCase):
    def test_camera_network_and_power_issues_stay_distinct(self):
        for query, expected in (
            ("Our surveillance video keeps freezing", "画面卡顿"),
            ("IP camera stream is lagging", "画面卡顿"),
            ("No link LED on an Ethernet socket", "端口指示灯不亮"),
            ("The port light stays off", "端口指示灯不亮"),
            ("Clients never obtain a DHCP lease", "获取不到IP地址"),
            ("PC doesn't get an IP address", "获取不到IP地址"),
            ("One PoE port won't power the AP", "PoE不供电"),
        ):
            with self.subTest(query=query):
                self.assertIn(expected, expand_support_query(query))
        for query in ("The freezer is cold", "LED color is green", "how long is a DHCP lease?"):
            self.assertEqual(expand_support_query(query), query)

    def test_specific_network_context_is_not_lost_to_offline(self):
        for text, word in [
            ("We use a static management address", "固定IP"),
            ("Can I specify a manual IP address?", "固定IP"),
            ("enable DHCP snooping", "DHCP侦听"),
            ("I can't bind my switch to my cloud account", "云网管"),
            ("交换机扫码后云平台添加不了设备", "绑定设备"),
            ("在云端已经看不到我的交换机", "设备离线"),
            ("scan a QR code to add this switch", "绑定设备"),
        ]:
            with self.subTest(text=text):
                self.assertIn(word, expand_support_query(text))
        for text in (
            "QR code on invoice", "static electricity", "address not found",
            "I forgot my cloud account name", "cloud management privacy policy",
        ):
            self.assertEqual(expand_support_query(text), text)
        self.assertNotIn("添加设备", expand_support_query("Unbind the switch from my cloud account"))

    def test_no_technical_answer_to_billing_request_with_model_number(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "model.txt").write_text(
                "GPS208 is an Ethernet switch with eight ports.", encoding="utf8"
            )
            client = Mock(available=True)
            index = Mock()
            index.search.return_value = []
            r = HybridKnowledgeRetriever(folder, {}, client, index)
            for text in (
                "GPS208 的报价和运费是多少？", "Can I get a price for GPS208?",
                "Please resend my invoice for the GPS208",
            ):
                with self.subTest(text=text):
                    self.assertEqual(r.search(text), [])
                    self.assertEqual(r.last_trace["mode"], "business")
            client.embed_query.assert_not_called()
            self.assertTrue(r.search("GPS208 port not working after reboot"))
            self.assertTrue(r.search("I purchased a GPS208. Can I use port mirroring?"))

    def test_diversify_only_same_article_above_threshold(self):
        def candidate(score, heading, source="kb.md"):
            return score, {"source": source, "section": heading}, {}

        heads = [
            candidate(0.97, "A > 客户常见中文表达"), candidate(0.91, "A > 检索关键词"),
            candidate(0.87, "A > 故障判断条件"), candidate(0.82, "B > 通用解决方案"),
            candidate(0.81, "A > 通用解决方案", "other.md"),
        ]
        rank = HybridKnowledgeRetriever._prioritize_guidance
        match = candidate(0.69, "A > 已确认的可能原因")
        original = heads + [match]
        result = rank(original, 3, 0.65)
        self.assertEqual(result[0], heads[0])
        self.assertIn(match, result[:3])
        self.assertEqual(sorted(x[0] for x in result), sorted(x[0] for x in original))
        self.assertEqual(rank(original, 3, 0.75)[:3], heads[:3])
        self.assertEqual(rank(original, 1, 0.65)[0], heads[0])
        self.assertEqual(rank([match, *heads], 3, 0.65)[0], match)

    def test_keep_diagnostic_conditions_but_deprioritize_other_keyword_lists(self):
        def row(score, heading):
            return score, {"source": "kb.md", "section": heading}, {}

        items = [
            row(0.95, "A > 客户常见中文表达"),
            row(0.94, "A > 故障判断条件"),
            row(0.92, "B > 检索关键词"),
            row(0.88, "A > 问题标题"),
            row(0.70, "A > 通用解决方案"),
        ]
        rank = HybridKnowledgeRetriever._prioritize_guidance
        for top_k in (3, 5):
            self.assertEqual(rank(items, top_k, 0.65)[:3], [items[0], items[1], items[4]])
        items[2] = row(0.92, "B > 转人工条件")
        self.assertEqual(rank(items, 3, 0.65)[:3], items[:3])
