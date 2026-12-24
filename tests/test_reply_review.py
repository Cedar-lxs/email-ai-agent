"""使用虚构的设备资料和模型响应验证回复复核，不访问真实模型或邮箱。"""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.reply_review import check_reply, matches_review
from email_agent.infrastructure.llm import AIProcessor

# 复核模型需要逐项确认的结论，缺少任意一项都不能作为放行依据。
VERDICT = dict.fromkeys(
    (
        "product",
        "version",
        "capabilities",
        "parameters",
        "grounding",
        "coverage",
        "commercial",
        "safety",
    ),
    True,
)


class ReplyReviewTests(unittest.TestCase):
    """验证规则和独立模型判断都能单独阻断发信。"""

    def setUp(self):
        """构造一封带有规格和版本的测试邮件。"""
        self.ai = AIProcessor.__new__(AIProcessor)
        self.ai._call_llm = Mock(return_value=json.dumps(VERDICT))
        self.question = "GS108 firmware V6.71, no link. Can I use 60W?"
        self.evidence = "GS108 FW 6.71: 30 W. Check link."

    def check(self, reply="For GS108 V6.71 check link. Limit: 30W."):
        """复用同一对来信和依据，单独替换草稿内容。"""
        return check_reply(self.ai, self.question, self.evidence, reply, model_enabled=True)

    def test_rules_override_model_and_do_not_trust_client_specs(self):
        """客户假设的瓦数、近似型号和旧版本即使获模型认可也须复核。"""
        result = self.check("GS108L V6.70 supports 60 W. Please factory reset it.")
        self.assertTrue({"product", "version", "parameters", "safety"} <= set(result["issues"]))
        self.assertEqual(result["status"], "flagged")
        self.assertIn("grounding", self.check("Visit https://unsafe.invalid/download.")["issues"])
        self.assertIn("commercial", self.check("We will issue a refund.")["issues"])

    def test_firmware_cannot_borrow_hardware_number(self):
        """即使两段文本的版本号集合相同也不能交换硬件、固件版本。"""
        self.question = "GS108 HW A1, FW 6.71"
        self.evidence = "GS108 HW A1 firmware 6.71"
        self.assertIn("version", self.check("Your GS108 HW 6.71 firmware A1.")["issues"])
        self.assertEqual(self.check("For GS108 H/W A1 F/W 6.71 check link.")["issues"], [])

    def test_matching_claims_and_edit_detection(self):
        """允许空格和大小写差异，草稿变动后不沿用通过结论。"""
        result = self.check()
        self.assertEqual(result["status"], "passed")
        self.assertTrue(matches_review(result, "For GS108 V6.71 check link. Limit: 30W."))
        self.assertFalse(matches_review(result, "For GS108 V6.71 check link. Limit: 90W."))
        prompt = self.ai._call_llm.call_args.args[0]
        for value in (self.question, self.evidence, "Limit: 30W."):
            self.assertIn(value, prompt)

    def test_model_can_reject_an_unanswered_question(self):
        """本地比对通过时仍须标出遗漏的问题和未经证实的功能。"""
        self.ai._call_llm.return_value = json.dumps(
            dict(VERDICT, coverage=False, capabilities=False)
        )
        result = self.check()
        self.assertEqual(set(result["issues"]), {"capabilities", "coverage"})
        self.assertEqual(result["status"], "flagged")

    def test_untrusted_or_partial_review_never_passes(self):
        """拒绝类型错误、重复键、不全的判断和包含自由文本的回复。"""
        for raw in (
            "{}",
            "null",
            json.dumps(dict(VERDICT, safety=1)),
            json.dumps(dict(VERDICT, note="secret")),
            '{"safety":false,' + json.dumps(VERDICT)[1:],
        ):
            with self.subTest(raw=raw):
                self.ai._call_llm.return_value = raw
                result = self.check()
                self.assertEqual(result["status"], "unavailable")
                self.assertNotIn("secret", str(result))

    def test_long_input_cannot_extend_generation_context(self):
        """来信超出起草范围时保留人工审核，不把额外的原文送去判定。"""
        self.question = "Link down\n" + "x" * 3001
        self.assertEqual(self.check()["status"], "unavailable")
        self.ai._call_llm.assert_not_called()

    def test_disabled_is_explicit_and_still_checks_risk(self):
        """关闭额外模型调用后，确定性检查继续运行。"""
        result = check_reply(
            self.ai, self.question, self.evidence, "Check link.", model_enabled=False
        )
        self.assertEqual(result["status"], "rules_only")
        result = check_reply(
            self.ai, self.question, self.evidence, "Use 80 W.", model_enabled=False
        )
        self.assertEqual(result["status"], "flagged")
        self.ai._call_llm.assert_not_called()
