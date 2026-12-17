"""收件地址从邮件头到待发送邮件的回归测试，不连接邮箱。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.domain.mail_address import validate_recipient
from email_agent.infrastructure.mail_fetcher import MailFetcher
from email_agent.infrastructure.mail_sender import MailSender


class ReplyAddressTests(unittest.TestCase):
    def setUp(self):
        self.fetcher = MailFetcher("imap.example.org", 993, "support@example.org", "")
        self.sender = MailSender("smtp.example.org", 465, "support@example.org", "")

    def parse(self, *headers):
        raw = "\r\n".join([*headers, "Subject: Question", "", "Please advise."])
        return self.fetcher.parse_raw_email(raw.encode("utf-8"))

    def test_reply_goes_to_exact_mailbox_not_display_name_or_partial_address(self):
        for source, expected in (
            ('"old@example.net" <actual@example.org>', "actual@example.org"),
            ("Jane <jane.d'cooper@example.org>", "jane.d'cooper@example.org"),
            ("Dawn <actual@corp.example-shop.org>", "actual@corp.example-shop.org"),
            ('"Doe, Emma"\r\n <emma+case@example.org>', "emma+case@example.org"),
        ):
            with self.subTest(source=source):
                mail = self.parse(f"From: {source}")
                reply = self.sender.build_reply_message(mail.sender, mail.subject, "Answer")
                self.assertEqual(reply["To"], expected)
                self.assertEqual(mail.address_error, "")
                self.assertEqual(mail.reply_to, "")

    def test_display_names_and_matching_reply_to(self):
        for label in ("=?utf-8?b?5ZGo5ZGo?=", "周周"):
            with self.subTest(label=label):
                mail = self.parse(
                    f"From: {label} <Zhou@example.org>",
                    "Reply-To: Customer <Zhou@EXAMPLE.ORG>",
                )
                self.assertEqual(mail.sender_name, "周周")
                self.assertEqual(mail.sender, "Zhou@example.org")
                self.assertEqual(mail.reply_to, "Zhou@EXAMPLE.ORG")
                self.assertFalse(mail.address_error)

    def test_unicode_display_name_keeps_apostrophe_and_ascii_domain_intact(self):
        for address in ("o'connor@xn--fsqu00a.xn--55qx5d", "o'connor@intranet"):
            with self.subTest(address=address):
                mail = self.parse(f"From: 陈女士 O’Connor <{address}>")
                self.assertEqual(mail.sender_name, "陈女士 O’Connor")
                self.assertEqual(mail.sender, address)
                self.assertEqual(validate_recipient(f" {address} "), address)
                self.assertFalse(mail.address_error)

    def test_non_ascii_mailbox_goes_to_review_without_guessing_an_ascii_address(self):
        for address in ("o'connor@例子.公司", "customer@faß.de", "用户@example.org"):
            with self.subTest(address=address):
                mail = self.parse(f"From: Customer <{address}>")
                self.assertTrue(mail.address_error)
                self.assertEqual(mail.sender, "")
                with self.assertRaises(ValueError):
                    validate_recipient(address)

    def test_delivery_rejects_display_names_lists_and_invalid_bare_addresses(self):
        for address in (
            None,
            "",
            "   ",
            "Customer <a@example.org>",
            "a@example.org, b@example.org",
            "a@example.org\r\nBcc: b@example.org",
            "a@example.org (comment)",
            "a@host-.org",
            "a..b@example.org",
        ):
            with self.subTest(address=address), self.assertRaises(ValueError):
                validate_recipient(address)

    def test_ambiguous_or_invalid_from_never_picks_one_recipient(self):
        for headers in (
            (),
            ("From: ",),
            ("From: a@example.org", "From: b@example.org"),
            ("From: a@example.org, b@example.org",),
            ("From: Team: a@example.org;",),
            ("From: Name <a@example.org",),
            ("From: a@example.org,",),
            ("From: a@example.org unexpected",),
            ("From: a@example..org",),
            ("From: a@-invalid.example.org",),
        ):
            with self.subTest(headers=headers):
                mail = self.parse(*headers)
                self.assertEqual(mail.sender, "")
                self.assertTrue(mail.address_error)
                self.assertEqual(mail.body_text, "Please advise.")

    def test_conflicting_reply_to_preserves_both_addresses_for_review(self):
        mail = self.parse("From: a@example.org", "Reply-To: Service <team@example.org>")
        self.assertEqual(mail.sender, "a@example.org")
        self.assertEqual(mail.reply_to, "team@example.org")
        self.assertTrue(mail.address_error)

    def test_invalid_reply_to_never_silently_falls_back_to_from(self):
        for headers in (
            ("Reply-To: ",),
            ("Reply-To: invalid",),
            ("Reply-To: Team: a@example.org;",),
            ("Reply-To: a@example.org, b@example.org",),
            ("Reply-To: a@example.org", "Reply-To: a@example.org"),
        ):
            with self.subTest(headers=headers):
                mail = self.parse("From: a@example.org", *headers)
                self.assertEqual(mail.sender, "a@example.org")
                self.assertEqual(mail.reply_to, "")
                self.assertTrue(mail.address_error)
