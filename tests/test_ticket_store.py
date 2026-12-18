"""在临时库中验证人工工单状态、并发修改和超时提醒范围。"""

import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.ticket_store import TicketConflict, TicketStore


class TicketStoreTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.db = EmailDB(str(Path(root.name) / "test.db"))
        self.addCleanup(self.db.conn.close)
        self.now = datetime(2026, 12, 18, 8)
        self.store = TicketStore(self.db, clock=lambda: self.now)

    def receive(self, key="A", status="escalated", subject="交换机", sender="client@example.org"):
        self.db.mark_processed(key, subject, sender, status=status, original_body="客户正文")
        with self.db.conn as conn:
            conn.execute(
                "UPDATE processed_emails SET first_processed_at=? WHERE message_id=?",
                (self.now.isoformat(" "), key),
            )

    def update(self, action, version, key="A", actor="worker", **kwargs):
        return self.store.update_ticket(key, action=action, actor=actor, version=version, **kwargs)

    def test_historical_escalation_is_visible_without_backfill_or_body(self):
        self.receive()
        self.receive("draft", "draft_ready")
        self.receive("replied", "replied")
        ticket = self.store.get_ticket("A")
        self.assertEqual(ticket["version"], 0)
        self.assertEqual(ticket["status"], "unassigned")
        self.assertEqual(ticket["assignee"], "")
        self.assertIsNone(ticket["resolved_at"])
        self.assertEqual(ticket["history"], [])
        self.assertIs(ticket["overdue"], False)
        self.assertNotIn("客户正文", str(ticket))
        self.assertEqual(self.store.list_tickets()["total"], 1)
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM manual_tickets").fetchone()[0], 0
        )
        for key in ("draft", "replied", "missing"):
            with self.assertRaises(LookupError):
                self.store.get_ticket(key)
            with self.assertRaises(LookupError):
                self.update("claim", 0, key=key)

    def test_full_cycle_audits_actors_without_changing_mail_or_sending(self):
        self.receive()
        before = dict(self.db.get_email("A"))
        item = self.update("claim", 0)
        self.assertEqual((item["status"], item["assignee"]), ("in_progress", "worker"))
        waiting = self.update("wait", 1, note="已询问设备型号")
        self.assertEqual(waiting["status"], "waiting_customer")
        reassigned = self.update("assign", 2, actor="manager", assignee=" 同事 ")
        self.assertEqual(reassigned["status"], "waiting_customer")
        self.assertEqual(reassigned["assignee"], "同事")
        self.assertEqual(self.update("resume", 3)["status"], "in_progress")
        self.update("note", 4, note="测试通过")
        closed = self.update("resolve", 5, note="已线下解决")
        self.assertTrue(closed["resolved_at"])
        self.assertEqual(self.store.list_tickets()["total"], 0)
        self.assertEqual(self.store.list_tickets(status="resolved")["total"], 1)
        self.update("note", 6, note="补充记录")
        reopened = self.update("reopen", 7, actor="manager", note="客户再次反馈")
        self.assertEqual(reopened["version"], 8)
        self.assertIsNone(reopened["resolved_at"])
        self.assertEqual(reopened["assignee"], "同事")
        history = TicketStore(self.db, clock=lambda: self.now).get_ticket("A")["history"]
        self.assertEqual(len(history), 8)
        self.assertEqual([event["action"] for event in history[:3]], ["reopen", "note", "resolve"])
        self.assertEqual(history[0]["actor"], "manager")
        self.assertEqual(history[0]["from_status"], "resolved")
        self.assertEqual(history[0]["to_status"], "in_progress")
        self.assertEqual(history[0]["note"], "客户再次反馈")
        self.assertEqual(history[0]["assignee"], "同事")
        self.assertEqual(dict(self.db.get_email("A")), before)

    def test_only_one_concurrent_claim_succeeds(self):
        self.receive()
        barrier = Barrier(2)

        def claim(actor):
            barrier.wait(timeout=5)
            try:
                return self.update("claim", 0, actor=actor)["assignee"]
            except TicketConflict:
                return "conflict"

        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(claim, ["张", "李"]))
        self.assertEqual(result.count("conflict"), 1)
        ticket = self.store.get_ticket("A")
        self.assertEqual(len(ticket["history"]), 1)
        self.assertIn(ticket["assignee"], result)
        with self.assertRaises(TicketConflict):
            self.update("note", 0, note="版本过期")

    def test_invalid_actions_and_input_cannot_change_history(self):
        self.receive()
        for kwargs in (
            {"actor": " "},
            {"version": False},
            {"version": 0.0},
            {"action": "unknown"},
            {"action": "note"},
            {"action": "note", "note": " "},
            {"note": None},
            {"action": "assign"},
            {"action": "assign", "assignee": "A" * 65},
            {"action": "assign", "assignee": "A\nB"},
            {"note": "A" * 1001},
            {"action": "claim", "assignee": "other"},
            {"action": []},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.update(**{"action": "claim", "version": 0, **kwargs})
        for action in ("resolve", "reopen", "resume", "wait"):
            with self.subTest(action=action), self.assertRaises(TicketConflict):
                self.update(action, 0, note="说明")
        self.assertEqual(self.store.get_ticket("A")["history"], [])
        self.update("claim", 0)
        with self.assertRaises(TicketConflict):
            self.update("claim", 1)
        with self.assertRaises(ValueError):
            self.update("resolve", 1)
        self.update("resolve", 1, note="已处理")
        with self.assertRaises(ValueError):
            self.update("reopen", 2, note="  ")
        with self.assertRaises(TicketConflict):
            self.update("assign", 2, assignee="张")
        self.assertEqual(self.store.get_ticket("A")["version"], 2)

    def test_list_counts_search_and_pagination(self):
        for key in "ABC":
            self.receive(key)
        self.receive("D", subject="100%_PoE")
        self.update("claim", 0)
        self.update("assign", 0, key="B", assignee="worker")
        self.update("wait", 1, key="B")
        self.update("claim", 0, key="C")
        self.update("resolve", 1, key="C", note="无需回复")
        result = self.store.list_tickets()
        self.assertEqual(result["total"], 3)
        self.assertEqual(
            result["counts"],
            {
                "unassigned": 1,
                "in_progress": 1,
                "waiting_customer": 1,
                "resolved": 1,
                "all": 4,
                "open": 3,
                "overdue": 0,
            },
        )
        self.assertTrue(all("history" not in x for x in result["tickets"]))
        self.assertEqual(self.store.list_tickets(query="%_")["total"], 1)
        self.assertEqual(self.store.list_tickets(query="CLIENT", assignee="worker")["total"], 2)
        self.assertEqual(self.store.list_tickets(assignee="work")["total"], 0)
        self.assertEqual(self.store.list_tickets(query="交换机")["counts"]["all"], 3)
        pages = [self.store.list_tickets("all", page=i, page_size=2) for i in (1, 2)]
        self.assertEqual({t["message_id"] for p in pages for t in p["tickets"]}, set("ABCD"))
        with self.assertRaises(ValueError):
            self.store.list_tickets(status="replied")
        with self.assertRaises(ValueError):
            self.store.list_tickets(page=10**40)

    def test_deleting_and_recreating_same_mail_does_not_inherit_history(self):
        self.receive()
        self.update("claim", 0, note="不能被新工单读取")
        with self.db.conn as conn:
            conn.execute("DELETE FROM processed_emails WHERE message_id='A'")
        self.receive()
        ticket = self.store.get_ticket("A")
        self.assertEqual(ticket["history"], [])
        self.assertEqual(ticket["assignee"], "")
        self.assertEqual(ticket["version"], 0)
        with self.assertRaises(TicketConflict):
            self.update("resolve", 1, note="旧页面")

    def test_audit_failure_rolls_back_the_assignment_and_version(self):
        self.receive()
        self.db.conn.executescript("""
            CREATE TRIGGER audit_failure BEFORE INSERT ON manual_ticket_history
            BEGIN SELECT RAISE(ABORT, 'test'); END;
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.update("claim", 0)
        ticket = self.store.get_ticket("A")
        self.assertEqual(
            (ticket["version"], ticket["status"], ticket["history"]), (0, "unassigned", [])
        )

    def test_manual_escalation_uses_microsecond_start_time_without_rounding(self):
        self.now = self.now.replace(microsecond=999999)
        self.receive()
        self.assertEqual(self.store.get_ticket("A")["created_at"], self.now.isoformat(" "))
        self.now += timedelta(hours=24, microseconds=-1)
        self.assertFalse(self.store.get_ticket("A")["overdue"])
        self.now += timedelta(microseconds=1)
        self.assertTrue(self.store.get_ticket("A")["overdue"])

    def test_unreliable_historical_time_never_uses_received_at_or_migration_time(self):
        self.receive()
        for value in (
            None,
            "",
            "bad",
            "2000-02-31 00:00:00",
            "2000-01-01",
            "2000-01-02 01:00:00.abcxyz",
        ):
            with self.db.conn as conn:
                conn.execute(
                    "UPDATE processed_emails SET first_processed_at=?, received_at='1999-01-01 00:00:00'",
                    (value,),
                )
            ticket = self.store.get_ticket("A")
            self.assertIsNone(ticket["created_at"])
            self.assertIs(ticket["overdue"], False)
        self.update("claim", 0)
        self.now += timedelta(hours=24)
        self.assertIs(self.store.get_ticket("A")["overdue"], True)

    def test_overdue_uses_followup_start_not_last_note(self):
        self.receive()
        self.now += timedelta(hours=23, minutes=59)
        self.update("note", 0, note="备注")
        self.assertEqual(self.store.list_tickets("overdue")["total"], 0)
        self.now += timedelta(minutes=1)
        self.assertEqual(self.store.list_tickets("overdue")["total"], 1)
        self.assertIs(self.update("claim", 1)["overdue"], False)
        self.now += timedelta(hours=24)
        self.assertIs(self.update("note", 2, note="记录")["overdue"], True)
        self.assertIs(self.update("assign", 3, assignee="other")["overdue"], False)
        self.update("wait", 4)
        self.now += timedelta(days=3)
        self.assertIs(self.store.get_ticket("A")["overdue"], False)
        self.assertIs(self.update("resume", 5)["overdue"], False)
        self.now += timedelta(days=2)
        self.assertEqual(self.store.list_tickets()["counts"]["overdue"], 1)
        self.update("resolve", 6, note="已解决")
        self.now += timedelta(days=2)
        self.assertEqual(self.store.list_tickets()["counts"]["overdue"], 0)
        self.assertIs(self.update("reopen", 7, note="复查")["overdue"], False)

    def test_monitor_without_workbench_schema_computes_overdue_read_only(self):
        db = EmailDB(str(Path(self.db.db_path).with_name("monitor.db")))
        self.addCleanup(db.conn.close)
        jobs = MailJobStore(db, clock=lambda: self.now)
        jobs.record_discovery(
            job_id="j",
            account="service@example.org",
            folder="INBOX",
            uid_validity="1",
            imap_uid=1,
            message_id="A",
            raw_path="unused",
            raw_sha256="unused",
        )
        db.mark_processed("A", "工单", "client@example.org", status="escalated")
        with db.conn as conn:
            conn.execute("UPDATE mail_jobs SET status='escalated'")
            conn.execute("UPDATE processed_emails SET first_processed_at='2026-12-17 08:00:00'")
        db.conn.execute("PRAGMA query_only=ON")
        self.assertEqual(
            TicketStore.overdue_since(db.conn, 0, self.now),
            [("A", "2026-12-17 08:00:00")],
        )
        self.assertEqual(TicketStore.overdue_since(db.conn, 1, self.now), [])

    def test_overdue_notification_scope_and_followup_identity(self):
        self.assertEqual(TicketStore.overdue_since(self.db.conn, 0, self.now), [])
        jobs = MailJobStore(self.db, clock=lambda: self.now)

        def discover(uid, key, status="escalated", sender="client@example.org"):
            self.receive(key, sender=sender)
            jobs.record_discovery(
                job_id=f"j-{uid}",
                account="service@example.org",
                folder="INBOX",
                uid_validity="1",
                imap_uid=uid,
                message_id=key,
                raw_path="unused",
                raw_sha256="unused",
            )
            with self.db.conn as conn:
                conn.execute("UPDATE mail_jobs SET status=? WHERE id=?", (status, f"j-{uid}"))

        discover(1, "old")
        floor = self.db.conn.execute("SELECT MAX(rowid) FROM mail_jobs").fetchone()[0]
        discover(2, "old")
        discover(3, "A")
        discover(4, "A")
        discover(5, "self", sender="SERVICE@example.org")
        discover(6, "duplicate", status="duplicate")
        discover(7, "sent")
        with self.db.conn as conn:
            conn.execute("""
                INSERT INTO outbound_deliveries
                    (id,business_message_id,email_message_id,recipient,subject,body,body_sha256,
                     status,created_by,created_at)
                VALUES ('id','sent','mid','example@example.org','','','x','accepted','worker','now')
            """)
        self.now += timedelta(hours=24)
        first = TicketStore.overdue_since(self.db.conn, floor, self.now)
        self.assertEqual(first, [("A", "2026-12-18 08:00:00")])
        self.update("claim", 0)
        self.assertEqual(TicketStore.overdue_since(self.db.conn, floor, self.now), [])
        self.now += timedelta(hours=24)
        second = TicketStore.overdue_since(self.db.conn, floor, self.now)
        self.assertEqual(len(second), 1)
        self.assertNotEqual(first, second)
        self.update("note", 1, note="跟进中")
        self.assertEqual(TicketStore.overdue_since(self.db.conn, floor, self.now), second)
        self.update("wait", 2)
        self.assertEqual(TicketStore.overdue_since(self.db.conn, floor, self.now), [])
