"""命令行入口。"""

import json
import sqlite3
import sys
from contextlib import closing

from email_agent.application.email_service import EmailAgent, usage
from email_agent.application.embedding_health import embedding_status
from email_agent.application.evaluation_service import RetrievalEvaluator
from email_agent.application.knowledge_service import KnowledgeService
from email_agent.application.quality_report import quality_report
from email_agent.application.support_evaluation import evaluate_support_cases
from email_agent.config import load_config
from email_agent.domain.models import RetrievalQuery
from email_agent.infrastructure.database_backup import backup_database
from email_agent.infrastructure.knowledge.factory import create_retriever
from email_agent.paths import get_project_paths, resolve_from_root


def _database_command(args: list[str]) -> int:
    """统计和维护不启动邮件处理。预览和统计只读，正式修复前先验证备份。"""
    flags = set(args[1:])
    if args[0] == "backup-db" and flags:
        return 2
    if args[0] == "repair-ticket-times" and (
        flags - {"--apply", "--all-statuses"} or len(flags) != len(args) - 1
    ):
        print("用法：python main.py repair-ticket-times [--all-statuses] [--apply]")
        return 2
    settings = load_config()
    paths = get_project_paths()
    source = resolve_from_root(settings["database"]["path"], paths.runtime_root).resolve(
        strict=True
    )
    if args[0] == "quality-report":
        if len(args) > 2 or (len(args) == 2 and not args[1].isdecimal()):
            raise ValueError("用法：python main.py quality-report [天数]")
        days = int(args[1]) if len(args) == 2 else 7
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=15)) as db:
            result = quality_report(db, settings, days=days)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    apply = "--apply" in args
    if args[0] == "backup-db" or apply:
        backup = backup_database(source, paths.data / "backups")
        print(f"已验证数据库备份 {backup}")
    if args[0] == "repair-ticket-times":
        from email_agent.infrastructure.processing_time import repair_first_processed_at

        mode = "rw" if apply else "ro"
        with closing(
            sqlite3.connect(source.as_uri() + "?mode=" + mode, uri=True, timeout=15)
        ) as db:
            db.row_factory = sqlite3.Row
            status = None if "--all-statuses" in flags else "draft_ready"
            result = repair_first_processed_at(db, apply=apply, status=status)
        print(json.dumps(result, ensure_ascii=False))
    return 0


def _retrieval_command(command: str, *, holdout: bool = False) -> int:
    """独立检查检索服务，不初始化收发件、告警或邮件数据库。"""
    config = load_config()
    paths = get_project_paths()
    retriever = create_retriever(config, paths.knowledge)
    index = getattr(retriever, "vector_index", None)
    try:
        if command == "rag-health":
            report = embedding_status(retriever, probe=True)
            ok = report["ok"]
        else:
            name = "support_holdout.jsonl" if holdout else "support_cases.jsonl"
            report = evaluate_support_cases(retriever, paths.root / "evaluation" / name)
            ok = report["evaluated"] and not report["degraded"] and not report["stale_ids"]
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if ok else 1
    finally:
        if index is not None:
            index.close()


def main(args=None) -> int:
    """分派命令并返回进程退出码，未指定命令时执行一轮邮件处理。"""
    args = list(sys.argv[1:] if args is None else args)
    # 无参数启动会实际处理一轮邮件。只检查邮箱连接时应显式传入 test。
    command = args[0] if args else "once"
    try:
        if command in {"rag-health", "rag-eval-support"}:
            if args == ["rag-eval-support", "--holdout"]:
                return _retrieval_command(command, holdout=True)
            return _retrieval_command(command) if len(args) == 1 else 2
        if command in {"backup-db", "repair-ticket-times", "quality-report"}:
            return _database_command(args)
        agent = EmailAgent()
        if command == "once":
            agent.run_once()
        elif command == "forever":
            agent.run_forever()
        # monitor 会执行告警检查并可能发送通知，monitor-status 只读取当前概况。
        elif command == "monitor":
            result = agent.monitoring.run_once()
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result.get("ok") else 1
        elif command == "monitor-status":
            print(json.dumps(agent.monitoring.summary(), ensure_ascii=False, indent=2))
        elif command in {"test-alert", "enable-mail-alerts"}:
            if command == "enable-mail-alerts":
                result = agent.monitoring.send_test_notification(enable_mail=True)
            else:
                result = agent.monitoring.send_test_notification()
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result.get("ok") else 1
        elif command == "disable-mail-alerts":
            agent.monitoring.disable_mail_notifications()
            print("已停用邮件数量提醒，保留运行告警。")
        elif command == "test":
            agent.test_connection()
        elif command == "drafts":
            agent.list_drafts()
        elif command == "review" and len(args) == 2:
            agent.review_draft(args[1])
        elif command == "edit" and len(args) == 3:
            agent.edit_draft(args[1], args[2])
        elif command == "approve" and len(args) == 2:
            agent.approve_draft(args[1])
        elif command == "reject" and len(args) >= 2:
            agent.reject_draft(args[1], " ".join(args[2:]) or "人工拒绝")
        elif command == "stats":
            agent.show_stats()
        elif command == "install-task":
            agent.install_task()
        elif command == "remove-task":
            agent.remove_task()
        elif command == "install-web-task":
            agent.install_web_task()
        elif command == "remove-web-task":
            agent.remove_web_task()
        elif command == "rag-build":
            stats = KnowledgeService(
                agent.retriever.knowledge_dir,
                agent.retriever,
                health_reporter=agent.health_reporter,
            ).rebuild()
            print(
                json.dumps(
                    {
                        "entries": stats.entries,
                        "sources": stats.sources,
                        "errors": stats.errors,
                        "index": agent.retriever.get_stats(),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        elif command == "rag-search" and len(args) >= 2:
            hits = agent.retriever.retrieve(RetrievalQuery(" ".join(args[1:])), agent.top_k)
            for hit in hits:
                print(f"{hit.score:.3f} | {hit.source} | {hit.section}\n{hit.content[:300]}\n")
        elif command == "rag-eval":
            evaluator = RetrievalEvaluator(agent.retriever)
            path = get_project_paths().data / "rag_evaluation.jsonl"
            # 评测问题由知识条目自动生成，用来检查检索能否找回原始来源。
            cases = evaluator.save_cases(path, 100)
            print(json.dumps(evaluator.evaluate(cases), ensure_ascii=False, indent=2))
        else:
            usage()
        return 0
    except Exception as exc:
        print(f"操作失败: {exc}")
        return 1
