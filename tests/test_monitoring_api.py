import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.web.app import create_app


class MonitoringApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = EmailDB(str(Path(self.temp.name) / "monitoring-api.db"))
        self.monitoring = Mock()
        self.monitoring.summary.return_value = {
            "alerts": {
                "open": 1,
                "acknowledged": 1,
                "active": 2,
                "critical": 2,
                "warning": 0,
            },
            "heartbeats": {},
            "dingtalk": {"configured": True, "channel": {}},
        }
        self.monitoring.list_alerts.return_value = {
            "alerts": [{"id": "alert-1", "status": "open"}],
            "total": 1,
            "page": 1,
            "page_size": 20,
        }
        self.monitoring.alert_detail.side_effect = lambda alert_id: (
            {"alert": {"id": alert_id}, "notifications": []} if alert_id == "alert-1" else None
        )
        self.monitoring.acknowledge.return_value = {"id": "alert-1", "status": "acknowledged"}
        self.monitoring.run_once.return_value = {"ok": True, "sent": 1}
        self.monitoring.send_test_notification.return_value = {
            "ok": True,
            "safe_summary": "钉钉通知已发送",
        }
        agent = SimpleNamespace(
            db=self.db,
            mail_jobs=MailJobStore(self.db),
            config={"workflow": {"mode": "semi_auto"}},
            monitoring=self.monitoring,
        )
        self.app = create_app(agent, object(), object(), True)
        self.client = self.app.test_client()
        setup = self.client.post(
            "/api/auth/setup",
            json={
                "username": "admin",
                "password": "SecureAdmin!2026",
                "confirm_password": "SecureAdmin!2026",
            },
        )
        self.csrf = {"X-CSRF-Token": setup.get_json()["csrf_token"]}

    def tearDown(self):
        self.db.conn.close()
        self.temp.cleanup()

    def test_read_endpoints_require_auth_and_validate_pagination(self):
        anonymous = self.app.test_client()
        self.assertEqual(anonymous.get("/api/monitoring/summary").status_code, 401)
        summary = self.client.get("/api/monitoring/summary")
        self.assertEqual(summary.status_code, 200)
        self.assertTrue(summary.get_json()["dingtalk"]["configured"])
        self.assertNotIn("secret", str(summary.get_json()).lower())
        self.assertEqual(self.client.get("/api/monitoring/alerts?status=bad").status_code, 400)
        self.assertEqual(self.client.get("/api/monitoring/alerts?page=x").status_code, 400)
        response = self.client.get(
            "/api/monitoring/alerts?status=open,acknowledged&page=1&page_size=200"
        )
        self.assertEqual(response.status_code, 200)
        self.monitoring.list_alerts.assert_called_with(["open", "acknowledged"], 1, 100)

    def test_detail_returns_404_for_unknown_alert(self):
        self.assertEqual(self.client.get("/api/monitoring/alerts/missing").status_code, 404)
        self.assertEqual(self.client.get("/api/monitoring/alerts/alert-1").status_code, 200)

    def test_mutations_require_csrf_and_validate_acknowledgment(self):
        self.assertEqual(
            self.client.post(
                "/api/monitoring/alerts/alert-1/acknowledge",
                json={"reason": "正在检查"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/monitoring/alerts/alert-1/acknowledge",
                json={"reason": "x"},
                headers=self.csrf,
            ).status_code,
            400,
        )
        response = self.client.post(
            "/api/monitoring/alerts/alert-1/acknowledge",
            json={"reason": "正在检查邮箱连接"},
            headers=self.csrf,
        )
        self.assertEqual(response.status_code, 200)
        self.monitoring.acknowledge.assert_called_once_with("alert-1", "admin", "正在检查邮箱连接")
        self.assertEqual(
            self.client.post("/api/monitoring/run", headers=self.csrf).status_code, 200
        )
        self.assertEqual(
            self.client.post("/api/monitoring/test-notification", headers=self.csrf).status_code,
            200,
        )

    def test_unconfigured_test_notification_returns_400(self):
        self.monitoring.send_test_notification.return_value = {
            "ok": False,
            "error_code": "not_configured",
            "safe_summary": "钉钉通知尚未配置",
        }
        response = self.client.post("/api/monitoring/test-notification", headers=self.csrf)
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("webhook", str(response.get_json()).lower())

    def test_mail_stats_include_monitoring_counts(self):
        response = self.client.get("/api/mails/stats")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["monitoring"],
            {
                "open": 1,
                "active": 2,
                "critical": 2,
                "warning": 0,
            },
        )


if __name__ == "__main__":
    unittest.main()
