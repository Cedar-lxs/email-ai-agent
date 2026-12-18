"""备份只操作临时库，覆盖 WAL、文件冲突以及异常退出。"""

import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.cli import main
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.database_backup import backup_database


class DatabaseBackupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.source = self.folder / "emails.db"
        self.dest = self.folder / "backups"
        self.db = EmailDB(str(self.source))
        self.addCleanup(self.db.conn.close)

    def test_wal_snapshot_can_be_reopened_and_does_not_change_with_source(self):
        self.db.mark_processed("example", "subject", "someone@example.org", status="draft_ready")
        self.assertTrue(self.source.with_suffix(".db-wal").exists())
        first = backup_database(self.source, self.dest)
        self.db.update_status("example", "rejected")
        second = backup_database(self.source, self.dest)
        self.assertNotEqual(first, second)
        for path, expected in [(first, "draft_ready"), (second, "rejected")]:
            self.assertEqual(path.parent, self.dest)
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(
                    db.execute("SELECT status FROM processed_emails").fetchone()[0], expected
                )

    def test_rejects_missing_files_and_unrelated_databases(self):
        bad = self.folder / "missing.db"
        with self.assertRaises(FileNotFoundError):
            backup_database(bad, self.dest)
        self.assertFalse(bad.exists())
        with closing(sqlite3.connect(bad)) as db:
            db.execute("CREATE TABLE unrelated(id INTEGER PRIMARY KEY)")
        with self.assertRaises(ValueError):
            backup_database(bad, self.dest)
        self.assertFalse(list(self.dest.glob("*")))

    def test_cli_preview_is_read_only_and_never_initializes_the_mail_agent(self):
        with (
            patch("email_agent.cli.EmailAgent") as agent,
            patch(
                "email_agent.cli.load_config", return_value={"database": {"path": str(self.source)}}
            ),
            patch("email_agent.cli.get_project_paths") as project_paths,
        ):
            project_paths.return_value.data = self.folder
            project_paths.return_value.runtime_root = self.folder
            self.assertEqual(main(["repair-ticket-times"]), 0)
            self.assertFalse(self.dest.exists())
            self.assertNotEqual(main(["repair-ticket-times", "--oops"]), 0)
            self.assertEqual(main(["backup-db"]), 0)
            self.assertEqual(len(list(self.dest.glob("*.db"))), 1)
            agent.assert_not_called()

    def test_all_statuses_are_opt_in_and_still_require_explicit_apply(self):
        with (
            patch(
                "email_agent.cli.load_config", return_value={"database": {"path": str(self.source)}}
            ),
            patch("email_agent.cli.backup_database", return_value=self.dest) as backup,
            patch(
                "email_agent.infrastructure.processing_time.repair_first_processed_at",
                return_value={},
            ) as repair,
        ):
            self.assertEqual(main(["repair-ticket-times", "--all-statuses"]), 0)
            self.assertEqual(repair.call_args.kwargs, {"apply": False, "status": None})
            backup.assert_not_called()
            self.assertEqual(main(["repair-ticket-times", "--apply", "--all-statuses"]), 0)
            self.assertEqual(repair.call_args.kwargs, {"apply": True, "status": None})
            backup.assert_called_once()
            self.assertNotEqual(main(["repair-ticket-times", "--apply", "--bad"]), 0)
            self.assertEqual(repair.call_count, 2)

    def test_failed_snapshot_prevents_any_repair(self):
        with (
            patch(
                "email_agent.cli.load_config", return_value={"database": {"path": str(self.source)}}
            ),
            patch("email_agent.cli.backup_database", side_effect=OSError("disk full")),
            patch("email_agent.infrastructure.processing_time.repair_first_processed_at") as repair,
        ):
            self.assertNotEqual(main(["repair-ticket-times", "--apply"]), 0)
            repair.assert_not_called()
