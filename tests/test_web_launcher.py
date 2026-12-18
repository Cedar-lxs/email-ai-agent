import runpy
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))


class WebLauncherTests(unittest.TestCase):
    def test_script_binds_all_ipv4_interfaces_without_debug(self):
        application = Mock()
        with patch.dict("os.environ", {}, clear=True):
            with patch("email_agent.web.app.create_app", return_value=application):
                runpy.run_path(str(PROJECT_ROOT / "web_app.py"), run_name="__main__")
        application.run.assert_called_once_with(
            host="0.0.0.0", port=8765, debug=False, threaded=False
        )

    def test_script_preserves_custom_port(self):
        application = Mock()
        with patch.dict("os.environ", {"WEB_PORT": "18877"}, clear=True):
            with patch("email_agent.web.app.create_app", return_value=application):
                runpy.run_path(str(PROJECT_ROOT / "web_app.py"), run_name="__main__")
        application.run.assert_called_once_with(
            host="0.0.0.0", port=18877, debug=False, threaded=False
        )

    def test_importing_launcher_does_not_start_service(self):
        with patch("email_agent.web.app.create_app") as factory:
            runpy.run_path(str(PROJECT_ROOT / "web_app.py"), run_name="launcher_import_test")
        factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
