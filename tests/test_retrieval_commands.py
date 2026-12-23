import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent import cli


class RetrievalCommandTests(unittest.TestCase):
    def invoke(self, command, report, *options):
        index = Mock()
        r = SimpleNamespace(vector_index=index)
        output = io.StringIO()
        check = "embedding_status" if command == "rag-health" else "evaluate_support_cases"
        with (
            patch.object(cli, "load_config", return_value={}),
            patch.object(cli, "EmailAgent", side_effect=AssertionError("unexpected mail startup")),
            patch.object(cli, "create_retriever", return_value=r) as create,
            patch.object(cli, check, return_value=report) as evaluate,
            redirect_stdout(output),
        ):
            code = cli.main([command, *options])
        self.assertEqual(json.loads(output.getvalue()), report)
        index.close.assert_called_once_with()
        create.assert_called_once()
        if command == "rag-health":
            evaluate.assert_called_once_with(r, probe=True)
        else:
            name = "support_holdout.jsonl" if options else "support_cases.jsonl"
            self.assertEqual(evaluate.call_args.args[1].name, name)
        return code

    def test_health_exits_nonzero_on_failure(self):
        for ok in (True, False):
            self.assertEqual(self.invoke("rag-health", {"ok": ok}), 0 if ok else 1)

    def test_evaluation_runs_without_email_agent(self):
        report = {"evaluated": 20, "degraded": 0, "stale_ids": []}
        self.assertEqual(self.invoke("rag-eval-support", report), 0)
        self.assertEqual(self.invoke("rag-eval-support", report, "--holdout"), 0)
        for issue in [{"degraded": 2}, {"stale_ids": ["missing"]}, {"evaluated": 0}]:
            self.assertEqual(self.invoke("rag-eval-support", {**report, **issue}), 1)
