import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class MonitoringFrontendTests(unittest.TestCase):
    def test_monitoring_route_navigation_api_and_controls_exist(self):
        router = (ROOT / "frontend/src/router/index.js").read_text(encoding="utf-8")
        layout = (ROOT / "frontend/src/views/Layout.vue").read_text(encoding="utf-8")
        api = (ROOT / "frontend/src/api/monitoring.js").read_text(encoding="utf-8")
        page = (ROOT / "frontend/src/views/Monitoring.vue").read_text(encoding="utf-8")

        self.assertIn("path: '/monitoring'", router)
        self.assertIn("Monitoring.vue", router)
        self.assertIn("运行监控", layout)
        self.assertIn("monitoring.active", layout)
        for endpoint in (
            "/monitoring/summary",
            "/monitoring/alerts",
            "/acknowledge",
            "/monitoring/run",
            "/monitoring/test-notification",
        ):
            self.assertIn(endpoint, api)
        for label in (
            "当前告警",
            "恢复历史",
            "确认原因",
            "立即检查",
            "测试通知",
            "钉钉通知尚未配置",
        ):
            self.assertIn(label, page)
        self.assertNotIn("Webhook", page)
        self.assertNotIn("DINGTALK_SECRET", page)

    def test_mail_notification_scope_and_unverified_channel_are_explicit(self):
        page = (ROOT / "frontend/src/views/Monitoring.vue").read_text(encoding="utf-8")
        for text in (
            "summary.dingtalk.mail_notifications_enabled",
            "新增邮件提醒已启用",
            "新增邮件提醒未启用",
            "仅推送新邮件、待审核和转人工的数量",
            "已配置，待验证",
            "上次发送成功",
        ):
            self.assertIn(text, page)
        self.assertNotIn("'可用'", page)

    def test_group_test_requires_configuration_and_confirmation_before_post(self):
        page = (ROOT / "frontend/src/views/Monitoring.vue").read_text(encoding="utf-8")
        self.assertIn(':disabled="!canTest"', page)
        self.assertIn("summary.value.dingtalk?.configured === true", page)
        handler = page.split("const sendTest = async () => {", 1)[1].split("onMounted(", 1)[0]
        self.assertIn("if (!canTest.value", handler)
        self.assertIn("群成员可见", handler)
        self.assertIn("await ElMessageBox.confirm(", handler)
        self.assertIn("if (!confirmed || !canTest.value) return", handler)
        self.assertLess(
            handler.index("await ElMessageBox.confirm("),
            handler.index("await monitoringApi.testNotification()"),
        )
        self.assertEqual(handler.count("monitoringApi.testNotification()"), 1)
        self.assertNotIn("monitoringApi.run()", handler)


if __name__ == "__main__":
    unittest.main()
