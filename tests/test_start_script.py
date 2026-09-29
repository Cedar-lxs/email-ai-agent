import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class StartScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.script = (PROJECT_ROOT / "start.bat").read_text(encoding="utf-8")
        cls.script_lower = cls.script.lower()
        launcher_path = PROJECT_ROOT / "scripts" / "start_web.ps1"
        cls.launcher = (
            launcher_path.read_text(encoding="utf-8") if launcher_path.exists() else ""
        )
        cls.launcher_lower = cls.launcher.lower()

    def test_starts_from_the_project_directory(self):
        self.assertIn('cd /d "%~dp0"', self.script_lower)
        self.assertIn("scripts\\start_web.ps1", self.script_lower)
        self.assertIn("$psscriptroot", self.launcher_lower)
        self.assertIn("web_app.py", self.launcher_lower)

    def test_uses_one_resolved_python_interpreter(self):
        self.assertIn("$pythonexe", self.launcher_lower)
        self.assertIn("-m", self.launcher_lower)
        self.assertIn("pip", self.launcher_lower)

    def test_restarts_only_this_projects_existing_server(self):
        self.assertIn("netstat.exe", self.launcher_lower)
        self.assertIn("invoke-restmethod", self.launcher_lower)
        self.assertIn("stop-process", self.launcher_lower)
        self.assertIn("web_app.py", self.launcher_lower)
        self.assertNotIn("get-nettcpconnection", self.launcher_lower)
        self.assertNotIn("无需重复启动", self.script)

    def test_rebuilds_stale_frontend_assets(self):
        self.assertIn("lastwritetimeutc", self.launcher_lower)
        self.assertIn('"run", "build"', self.launcher_lower)

    def test_does_not_advertise_legacy_ui_or_default_password(self):
        self.assertNotIn("admin123", self.script_lower)
        self.assertNotIn("flask 界面（旧）", self.script_lower)


if __name__ == "__main__":
    unittest.main()
