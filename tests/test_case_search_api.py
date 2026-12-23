"""相似案例检索只能在认证会话中读取，不允许经检索接口执行投递。"""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.infrastructure.database import EmailDB
from email_agent.web.app import create_app


class CaseSearchApiTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        db = EmailDB(str(Path(root.name) / "cases.db"))
        self.addCleanup(db.conn.close)
        self.app = create_app(SimpleNamespace(db=db), testing=True)
        self.client = self.app.test_client()
        key = "TestLocalExample!541"
        self.client.post(
            "/api/auth/setup", json={"username": "tester", "password": key, "confirm_password": key}
        )
        self.csrf = {"X-CSRF-Token": self.client.get_cookie("email_agent_csrf").value}
        self.endpoint = "/api/cases/search"
        self.search = Mock()
        self.app.extensions["services"].case_search = self.search
        self.search.search.return_value = {"cases": [], "total": 0, "pool_size": 1}

    def test_query_preserves_special_ids_and_does_not_cache_or_allow_anonymous_search(self):
        self.assertEqual(self.app.test_client().post(self.endpoint, json={}).status_code, 401)
        self.assertEqual(self.client.post(self.endpoint, json={}).status_code, 403)
        values = {
            "message_id": "/a+b?/id@example.org",
            "intent": "故障排查",
            "limit": 7,
            "q": "  PoE 断电  ",
        }
        result = self.client.post(self.endpoint, json=values, headers=self.csrf)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.get_json()["pool_size"], 1)
        self.assertIn("no-store", result.headers.get("Cache-Control", ""))
        self.search.search.assert_called_once_with(
            message_id=values["message_id"], query="PoE 断电", intent="故障排查", limit=7
        )

    def test_rejects_invalid_inputs_and_hides_error_details(self):
        for values in (
            {"limit": 0},
            {"limit": 21},
            {"limit": "x"},
            {"q": "x" * 201},
            {"intent": "unknown"},
            {"message_id": "x" * 4097},
            {"limit": True},
            {"q": []},
            {"message_id": 2},
            ["invalid"],
        ):
            self.assertEqual(
                self.client.post(self.endpoint, json=values, headers=self.csrf).status_code, 400
            )
        self.search.search.assert_not_called()
        self.search.search.side_effect = LookupError("private@email.net")
        response = self.client.post(self.endpoint, json={"message_id": "key"}, headers=self.csrf)
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("private", str(response.get_json()))
