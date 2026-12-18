import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.cli import main
from email_agent.infrastructure.windows_tasks import WindowsTaskManager

ROOT = Path(__file__).resolve().parents[1]


class WindowsTaskManagerTests(unittest.TestCase):
    def test_install_creates_mail_and_monitor_tasks_with_safe_settings(self):
        runner = Mock(return_value=SimpleNamespace(returncode=0, stdout="", stderr=""))
        manager = WindowsTaskManager(runner=runner, clock=lambda: datetime(2026, 9, 29, 12, 0, 0))
        pythonw = Path(r"D:\Python\pythonw.exe")
        script = Path(r"D:\email-ai-agent\main.py")

        result = manager.install_pair(pythonw, script)

        self.assertTrue(result["ok"])
        calls = [call.args[0] for call in runner.call_args_list]
        rendered = "\n".join(" ".join(command) for command in calls)
        self.assertIn("EmailAIAgentSemiAuto", rendered)
        self.assertIn("EmailAIAgentMonitor", rendered)
        self.assertIn('main.py" once', rendered)
        self.assertIn('main.py" monitor', rendered)
        self.assertIn("MINUTE /MO 5", rendered)
        monitor_create = next(
            command
            for command in calls
            if command[0] == "schtasks" and "EmailAIAgentMonitor" in command
        )
        self.assertIn("/ST", monitor_create)
        self.assertIn("12:02", monitor_create)
        self.assertIn("WorkingDirectory", rendered)
        self.assertIn("StartWhenAvailable=$true", rendered)
        self.assertIn("Hidden=$true", rendered)
        self.assertIn("MultipleInstances='IgnoreNew'", rendered)

    def test_remove_attempts_both_tasks_even_when_one_is_missing(self):
        runner = Mock(
            side_effect=[
                SimpleNamespace(returncode=1, stdout="missing", stderr=""),
                SimpleNamespace(returncode=0, stdout="deleted", stderr=""),
            ]
        )
        result = WindowsTaskManager(runner=runner).remove_pair()
        self.assertEqual(runner.call_count, 2)
        self.assertEqual(set(result["tasks"]), {"EmailAIAgentSemiAuto", "EmailAIAgentMonitor"})


class MonitoringConfigurationTests(unittest.TestCase):
    def test_defaults_and_secret_placeholders_are_present(self):
        config = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
        monitoring = config["monitoring"]
        self.assertEqual(monitoring["interval_minutes"], 5)
        self.assertEqual(monitoring["reminder_cooldown_minutes"], 60)
        self.assertEqual(monitoring["recovery_consecutive_checks"], 2)
        self.assertEqual(monitoring["rules"]["imap_consecutive_failures"], 3)
        self.assertEqual(monitoring["rules"]["llm_failure_rate"], 0.5)
        self.assertNotIn("webhook", str(monitoring).lower())
        env = (ROOT / ".env.example").read_text(encoding="utf-8")
        self.assertIn("DINGTALK_WEBHOOK_URL=\n", env)
        self.assertIn("DINGTALK_SECRET=\n", env)

    def test_mail_reminders_require_explicit_opt_in_and_can_be_stopped_without_sending(self):
        monitoring = Mock()
        monitoring.send_test_notification.return_value = {"ok": False}
        agent = SimpleNamespace(monitoring=monitoring)
        with patch("email_agent.cli.EmailAgent", return_value=agent):
            self.assertEqual(main(["enable-mail-alerts"]), 1)
            self.assertEqual(main(["disable-mail-alerts"]), 0)
        monitoring.send_test_notification.assert_called_once_with(enable_mail=True)
        monitoring.disable_mail_notifications.assert_called_once_with()
        monitoring.run_once.assert_not_called()

    def test_cli_monitor_commands_delegate_and_fail_test_alert_safely(self):
        monitoring = SimpleNamespace(
            run_once=Mock(return_value={"ok": True}),
            summary=Mock(return_value={"alerts": {"open": 0}}),
            send_test_notification=Mock(return_value={"ok": False, "error_code": "not_configured"}),
        )
        agent = SimpleNamespace(monitoring=monitoring)
        with patch("email_agent.cli.EmailAgent", return_value=agent):
            self.assertEqual(main(["monitor"]), 0)
            self.assertEqual(main(["monitor-status"]), 0)
            self.assertEqual(main(["test-alert"]), 1)
        monitoring.run_once.assert_called_once_with()
        monitoring.summary.assert_called_once_with()
        monitoring.send_test_notification.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
