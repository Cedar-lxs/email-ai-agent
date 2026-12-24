import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.domain.mail_exclusion import exclusion_reason


class MailExclusionTests(unittest.TestCase):
    def test_facebook_sender_takes_precedence_over_content(self):
        for sender in (
            "notification@facebookmail.com",
            "Facebook <notice@MAIL.FACEBOOK.COM>",
            '"Service, Facebook" <security@account.facebookmail.com>',
            "support@fb.com",
        ):
            with self.subTest(sender=sender):
                self.assertEqual(exclusion_reason(sender, "Account issue", "无法登录"), "facebook")

    def test_sender_display_name_and_lookalike_domains_do_not_hide_real_mail(self):
        for sender in (
            "Facebook <buyer@example.org>",
            '"sender@facebook.com" <buyer@example.org>',
            "buyer@notfacebook.com",
            "buyer@facebookmail.com.example.org",
            "buyer@my-facebook.com",
            "notice@facebook.com, buyer@example.org",
            "facebook.com",
            "@facebookmail.com",
        ):
            with self.subTest(sender=sender):
                self.assertEqual(exclusion_reason(sender, "Facebook", "See Facebook ads."), "")

    def test_promotions_include_exhibitions_and_booth_service_advertising(self):
        for subject, body in (
            ("邀请函｜深圳国际电子展", ""),
            ("欢迎莅临我司广交会展位", ""),
            ("2026 展会邀请", ""),
            ("展会通知，招商正式启动", ""),
            ("电子展，欢迎参观", ""),
            ("快来参观我们的展位！", ""),
            ("深圳展台设计搭建一站式服务", ""),
            ("展览搭建服务", ""),
            ("國際展會", "誠邀您蒞臨展場，參觀體驗"),
            ("展覽設計服務", "承接展場搭建"),
            ("展会合作", "为参展商提供展品运输服务，欢迎联系"),
            ("展运服务", "展览展位及展商咨询"),
            ("展会邀请函", "如无法显示邮件内容，请点击链接查看。"),
            ("展设", "专业搭建各类展览，提供设计"),
            ("展商名录及参展商名单", ""),
            ("Invitation to the electronics expo", ""),
            ("Visit our booth", "If you cannot see this email, view it online."),
            ("Meet us at the Canton Fair", ""),
            ("Trade Fair 2026 | Hall 3, Booth A42", ""),
            ("We're exhibiting at CES", ""),
            ("Our booth at the fair", "Come and visit!"),
            ("Trade show exhibitor list for sale", ""),
            ("Exhibition booth design and construction", ""),
            ("CES 2027", "<p>Visit our <b>booth</b> B12!</p>"),
            ("行业动态", "诚邀您参加本届国际博览会，现场体验新品。"),
            ("【广告】企业邮箱解决方案", ""),
            ("广告", ""),
            ("双十一限时促销，立即抢购", ""),
            ("Exclusive offer: 30% OFF Ethernet switches", ""),
            ("Special prices, save 10%", ""),
            ("New arrivals", "Shop&nbsp;now and save 30% on all switches."),
            ("Black Friday Sale", "See all discounts"),
            ("Promotional offer", ""),
        ):
            with self.subTest(subject=subject):
                self.assertEqual(exclusion_reason("sales@example.org", subject, body), "promotion")

    def test_weaker_marketing_signals_need_corroboration(self):
        for subject in (
            "Exporting worldwide",
            "Our latest export offer",
            "Global sales export",
            "We supply electrical products",
            "新品发布",
            "Product newsletter",
        ):
            with self.subTest(subject=subject):
                self.assertEqual(exclusion_reason("", subject), "")
                self.assertEqual(exclusion_reason("", subject, bulk=True), "promotion")
                self.assertEqual(exclusion_reason("", subject, "Unsubscribe"), "promotion")

    def test_exhibitor_services_with_separated_pitch_terms(self):
        for subject, body in (
            ("展場與展臺規劃", "展位與展台、展場整體裝潢，參展期間歡迎聯繫。"),
            ("", "展商国际货运，展会联系。展品专业团队，提供国际展览运输及货运代理。"),
            ("运输 | 展运物流", "各位展商，运输合作请联系。服务包括报关、展位配送及展览物流。"),
        ):
            with self.subTest(subject=subject):
                self.assertEqual(exclusion_reason("", subject, body), "promotion")
                self.assertEqual(exclusion_reason("", subject, "交换机现场断网。" + body), "")

    def test_long_export_campaign_checks_footer_but_ignores_forwarded_unsubscribe(self):
        title = "Boost your global export and direct sales"
        body = "Global selling for suppliers, store listing." + "Sample details. " * 480
        self.assertEqual(exclusion_reason("", title, body), "")
        self.assertEqual(exclusion_reason("", title, body + "\nUnsubscribe"), "promotion")
        self.assertEqual(exclusion_reason("", title, body + "\n> Unsubscribe"), "")
        quoted = "Our comments.\n-----Original Message-----\n" + body + "\nUnsubscribe"
        self.assertEqual(exclusion_reason("", title, quoted), "")

    def test_customer_mail_is_not_hidden_by_mentions_footers_or_quoted_promotions(self):
        for subject, body in (
            ("Facebook notification settings", "I found your switch through Facebook."),
            ("Canton Fair", "We met at the expo. Can I get a quote for 20 units?"),
            ("展会上买的交换机无法供电", "请协助排查。"),
            ("展会邀请函", "我们的交换机在展位现场不断掉线，请帮忙。"),
            ("展台搭建期间网络故障", "交换机重启后设备离线。"),
            ("展台搭建", "本次用的交换机如何设置 VLAN？"),
            ("促销期间购买的交换机", "请问怎样安装？"),
            ("展品运输", "请提供这台交换机的包装尺寸和重量。"),
            ("Exhibition booth setup", "The switch is offline at the trade show."),
            ("Switch not working", "Visit our booth at the expo!"),
            ("My switch won't turn on", "Visit our booth at the expo!"),
            ("Can't connect to LAN", "Meet us at the Canton Fair!"),
            ("How do I configure VLAN?", "Visit our booth at the expo!"),
            ("Exporting configuration", "How do I export the VLAN settings? Unsubscribe"),
            ("Export", "Invitation to review our export documents."),
            ("Account activity", "Unsubscribe | Manage preferences"),
            ("Ad hoc network", "Can I set up a VLAN using this switch?"),
            ("AD domain setup", "Windows authentication settings"),
            ("Re: Special offer", "We need a quote for ten switches."),
            ("回复：展会邀请函", "请将合同发给我们。"),
            ("轉發：展會邀請函", "請聯繫客戶。"),
            ("Support request", "Hello.\nOn Wednesday, Bob wrote:\nVisit our booth at the expo."),
            ("询问", "您好\n-----原始邮件-----\n诚邀您参加国际博览会"),
            ("Question", "Hello\n> Limited time offer, 50% off!"),
            ("Details", "<p>Hello</p><blockquote>Shop now and save 30%</blockquote>"),
        ):
            with self.subTest(subject=subject):
                reason = exclusion_reason("customer@example.org", subject, body, bulk=True)
                self.assertEqual(reason, "")

    def test_handles_missing_fields_from_old_records(self):
        self.assertEqual(exclusion_reason(None, None, None), "")


if __name__ == "__main__":
    unittest.main()
