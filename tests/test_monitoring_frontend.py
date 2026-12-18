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


if __name__ == "__main__":
    unittest.main()
