"""收件、分流、起草、审核与投递的应用入口。"""

import asyncio
import imaplib
import os
import sqlite3
import subprocess
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path

from email_agent.application.alert_engine import AlertEngine
from email_agent.application.decision_audit import build_decision_trace
from email_agent.application.delivery_service import (
    AutomaticDeliveryPaused,
    DeliveryService,
    DeliveryUncertainError,
)
from email_agent.application.health_reporting import HealthReporter
from email_agent.application.mail_ingestion import MailIngestionService
from email_agent.application.mail_retrieval import MailEvidence, MailRetrieval
from email_agent.application.mail_worker import MailJobWorker
from email_agent.application.monitoring_service import MonitoringService
from email_agent.application.reply_review import DraftReview
from email_agent.application.review_service import ReviewService
from email_agent.config import load_config
from email_agent.domain.mail_jobs import DeliveryCancelledError, JobStatus, current_job_lease
from email_agent.domain.mail_routing import (
    current_request_body,
    reply_requires_manual_review,
    requires_direct_handoff,
    requires_manual_review,
)
from email_agent.domain.models import RetrievalQuery
from email_agent.domain.web_query import public_search_text
from email_agent.infrastructure.attachment_storage import (
    AttachmentStorage,
    format_attachment_context,
)
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.dingtalk import DingTalkNotifier
from email_agent.infrastructure.knowledge.factory import create_retriever
from email_agent.infrastructure.llm import AIProcessor
from email_agent.infrastructure.mail_fetcher import MailFetcher
from email_agent.infrastructure.mail_filter_store import filter_reason
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.mail_sender import MailSender, SmtpOutcome
from email_agent.infrastructure.media_storage import MediaStorage
from email_agent.infrastructure.monitoring_store import MonitoringStore
from email_agent.infrastructure.multimodal import MultimodalAnalyzer, format_multimodal_context
from email_agent.infrastructure.product_index import (
    ProductIndex,
)
from email_agent.infrastructure.raw_mail_spool import RawMailSpool
from email_agent.infrastructure.web_search import TavilyWebSearchClient
from email_agent.infrastructure.windows_tasks import WindowsTaskManager
from email_agent.logger import get_logger, setup_logger
from email_agent.paths import get_project_paths, resolve_from_root


def _safe_print(*args, **kwargs):
    """在 pythonw 等无控制台环境中静默跳过终端输出。"""
    if sys.stdout is not None:
        print(*args, **kwargs)


class EmailAgent:
    """协调收件、意图分流、知识检索、回复审核和投递，供定时任务与工作台共用。"""

    def __init__(self, config_path: str = None):
        """根据运行配置建立邮箱、队列和审核服务，绑定当前邮箱的资料目录。"""
        # 当前实例使用的邮件、模型、检索和工作流配置。
        self.config = load_config(config_path)
        paths = get_project_paths()

        # 日志路径相对于运行目录解析，便于在计划任务和手动启动时写入同一位置。
        log_dir = resolve_from_root(
            self.config.get("logging", {}).get("dir", "./logs"), paths.runtime_root
        )
        log_level = self.config.get("logging", {}).get("level", "INFO")
        setup_logger("email_agent", log_dir, log_level)
        # 记录单轮收件、任务处理和依赖服务的异常。
        self.logger = get_logger("email_agent")
        self.logger.info("=" * 60)
        self.logger.info("EmailAgent 初始化开始")

        # 数据库和草稿跟随运行目录，升级代码后仍可沿用原有邮件和审核记录。
        db_path = resolve_from_root(self.config["database"]["path"], paths.runtime_root)
        draft_path = resolve_from_root(self.config["workflow"]["draft_dir"], paths.runtime_root)
        # 保存邮件内容、处理状态、决策摘要和工作台设置。
        self.db = EmailDB(str(db_path))
        mail = self.config["mail"]
        # 以当前邮箱身份生成草稿或向 SMTP 提交回复。
        self.sender = MailSender(
            mail["smtp_server"],
            mail["smtp_port"],
            mail["account"],
            mail["password"],
            self.config["ai"].get("company", "Technical Support"),
        )
        # 用于意图识别、翻译及回复生成的模型客户端。
        self.ai = AIProcessor(self.config["ai"])
        # 兼容旧调用的知识库入口，提供本地索引和标识符提取。
        self.kb = create_retriever(self.config, paths.knowledge)
        # 与知识库共用同一实例，供邮件处理和检索评测调用。
        self.retriever = self.kb
        # 每次本地检索最多召回的候选片段数，后续还需按分数筛选。
        self.top_k = int(self.config.get("rag", {}).get("top_k", 3))
        # 优先沿用工作台上次保存的模式，首次运行才取配置文件的默认值。
        self._refresh_workflow_mode()
        # 待审核回复的本地文件目录。
        self.draft_dir = str(draft_path)
        # 本地知识不足时可用的公开技术资料搜索客户端。
        self.web_search = TavilyWebSearchClient(self.config.get("web_search", {}))
        # 允许外搜的意图及引用搜索结果后的自动发信限制。
        self.web_search_config = self.config.get("web_search", {})
        # 图片、视频及衍生关键帧的存放根目录。
        self.media_root = paths.data / "media"
        # 保存邮件媒体并生成供审核页读取的文件清单。
        self.media_storage = MediaStorage(self.media_root, self.config.get("multimodal", {}))
        # 保存普通附件，按配置提取可供起草参考的文本。
        self.attachment_storage = AttachmentStorage(
            paths.data / "attachments", self.config.get("attachments", {})
        )
        # 从邮件媒体中识别设备信息、故障表现和操作风险。
        self.multimodal_analyzer = MultimodalAnalyzer(self.config)
        product_index_config = self.config.get("product_index", {})
        # 通过型号核对产品规格，关闭产品索引时使用空索引。
        self.product_index = (
            ProductIndex.from_knowledge(paths.knowledge)
            if (product_index_config.get("enabled", True))
            else ProductIndex()
        )

        processing = self.config.get("processing", {})
        # 同时处理的邮件数量上限。
        self.max_concurrent = int(processing.get("max_concurrent", 3))
        # IMAP 初筛和任务过期检查共用的回溯天数。
        self.mail_lookback_days = int(processing.get("mail_lookback_days", 30))
        # 当前收件账号，限定任务归属及原件访问范围。
        self.mail_account = mail["account"]
        # 管理收件游标、处理租约、审核版本和投递记录。
        self.mail_jobs = MailJobStore(
            self.db, prepared_lease_seconds=processing.get("lease_seconds", 600)
        )
        # 保存轮询心跳、健康事件、告警和待发通知。
        self.monitoring_store = MonitoringStore(self.db)
        # 将外部调用结果转为监控事件，避免写入异常中断收件。
        self.health_reporter = HealthReporter(self.monitoring_store, self.logger)
        monitoring_config = self.config.get("monitoring", {})
        # 按运行信号和邮件队列积压量评估告警。
        self.alert_engine = AlertEngine(
            self.monitoring_store,
            self.mail_jobs,
            monitoring_config,
            logger=self.logger,
        )
        dingtalk_config = monitoring_config.get("dingtalk", {})
        # 钉钉通知客户端，地址和签名密钥从运行环境读取。
        self.dingtalk_notifier = DingTalkNotifier(
            os.getenv("DINGTALK_WEBHOOK_URL", ""),
            secret=os.getenv("DINGTALK_SECRET", ""),
            timeout_seconds=dingtalk_config.get("timeout_seconds", 10),
            retries=dingtalk_config.get("retries", 2),
            enabled=dingtalk_config.get("enabled", True),
        )
        # 负责独立的监控轮询、通知投递与工作台查询。
        self.monitoring = MonitoringService(
            self.alert_engine,
            self.monitoring_store,
            self.dingtalk_notifier,
            monitoring_config,
        )
        # 暂存原始邮件，供失败重试和收件地址复核。
        self.raw_spool = RawMailSpool(paths.data / "inbox_spool")
        self.mail_jobs.bind_mailbox(self.mail_account, self.raw_spool)
        # 按 UID 增量扫描收件箱并登记持久化任务。
        self.ingestion = MailIngestionService(
            self.mail_jobs,
            self.raw_spool,
            self.mail_account,
            "INBOX",
            batch_size=processing.get("batch_size", 20),
            lookback_days=self.mail_lookback_days,
        )
        # 在发信前登记回复快照，按 SMTP 结果更新投递状态。
        self.delivery = DeliveryService(
            self.mail_jobs,
            self.sender,
            smtp_timeout=processing.get("smtp_timeout", 30),
            send_lease_seconds=processing.get("lease_seconds", 600),
        )
        # 按并发上限领取队列任务，处理续租与失败重试。
        self.worker = MailJobWorker(
            self.mail_jobs,
            self.raw_spool,
            parse_raw_email=self._fetcher().parse_raw_email,
            batch_size=processing.get("batch_size", 20),
            max_concurrent=self.max_concurrent,
            max_attempts=processing.get("max_attempts", 3),
            retry_delays=processing.get("retry_delays_seconds", [60, 300, 1800]),
            lease_seconds=processing.get("lease_seconds", 600),
            lookback_days=self.mail_lookback_days,
        )
        # 可清理任务的邮件原件保留天数。
        self.spool_retention_days = int(processing.get("spool_retention_days", 30))
        # 为命令行及工作台提供统一的草稿审核和批准发送流程。
        self.review = ReviewService(self.db, self.delivery, draft_path)
        self.logger.info(
            f"EmailAgent 初始化完成: mode={self.mode}, max_concurrent={self.max_concurrent}"
        )
        self.logger.info("=" * 60)

    def _fetcher(self):
        """按当前邮箱配置创建独立的 IMAP 客户端，连接由调用方管理。"""
        mail = self.config["mail"]
        return MailFetcher(
            mail["imap_server"],
            mail["imap_port"],
            mail["account"],
            mail["password"],
            timeout=mail.get("imap_timeout", 30),
        )

    def run_once(self):
        """以同步方式运行一次异步收件和队列处理，返回本轮任务结果。"""
        return asyncio.run(self.run_once_async())

    async def run_once_async(self):
        """恢复过期任务、拉取来信、处理队列并将已完成任务的已读状态同步回邮箱。"""
        _safe_print(f"\n{'=' * 50}\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] 开始检查新邮件")
        self._refresh_workflow_mode()
        self.logger.info("开始新一轮邮件检查")
        monitoring_store = getattr(self, "monitoring_store", None)
        if monitoring_store:
            try:
                monitoring_store.start_heartbeat("mail_poll")
            except Exception as exc:
                self.logger.warning("Mail poll heartbeat start failed: %s", exc.__class__.__name__)
        # 心跳的成功标记反映本轮收信结果，单封邮件的处理结果单独记在任务表中。
        poll_success = False
        poll_error_code = ""
        # 先处理上次中断留下的过期租约，再由工作进程领取可执行的任务。
        self.mail_jobs.recover_expired()
        self._cleanup_expired_spool()
        fetcher = self._fetcher()
        try:
            await fetcher.connect_async()
            result = await asyncio.to_thread(self.ingestion.ingest, fetcher)
            self.logger.info(
                "UID 扫描完成: uid_validity=%s scanned=%s discovered=%s",
                result.uid_validity,
                len(result.scanned_uids),
                len(result.discovered_job_ids),
            )
            deferred = getattr(result, "deferred_uids", ())
            if deferred:
                self.logger.warning("本轮有 %d 封邮件已登记补拉", len(deferred))
                poll_error_code = self._health_failure(
                    "imap", "ingest", RuntimeError("部分邮件拉取失败，已登记补拉")
                )
            else:
                poll_success = True
                self._health_success("imap", "ingest")
        except Exception as exc:
            poll_error_code = self._health_failure("imap", "ingest", exc)
            _safe_print(f"邮箱收件失败，本地任务继续处理: {exc}")
            self.logger.error("IMAP ingest failed; durable jobs will still run: %s", exc)
        finally:
            await fetcher.disconnect_async()

        # 处理本地积压和到期重试任务，即使本轮连接邮箱失败也能继续。
        account = getattr(self, "mail_account", None)
        results = await self.worker.run_available(self.process_job_email_async, account=account)
        terminal = self.mail_jobs.jobs_ready_to_mark_seen(account=account)
        if terminal:
            marker = self._fetcher()
            try:
                await marker.connect_async()
                current_uid_validity = str(await asyncio.to_thread(marker.select_folder, "INBOX"))
                for job in terminal:
                    # 重新连接后，只有邮箱版本一致，旧 UID 才能用于标记已读。
                    if job["uid_validity"] != current_uid_validity:
                        self.mail_jobs.record_seen(job["id"], result="uidvalidity_expired")
                        continue
                    try:
                        await asyncio.to_thread(marker.mark_uid_seen, job["imap_uid"])
                    except Exception as exc:
                        self.mail_jobs.defer_uid(
                            job["account"],
                            job["folder"],
                            job["uid_validity"],
                            job["imap_uid"],
                            "seen",
                        )
                        self.logger.warning("单封已读同步延后，错误类型 %s", type(exc).__name__)
                        if isinstance(exc, (imaplib.IMAP4.abort, OSError, EOFError)):
                            break
                        continue
                    self.mail_jobs.record_seen(job["id"], result="marked")
            except Exception as exc:
                self.logger.warning("IMAP seen sync deferred: %s", exc)
            finally:
                await marker.disconnect_async()
        if monitoring_store:
            try:
                monitoring_store.finish_heartbeat(
                    "mail_poll", success=poll_success, error_code=poll_error_code
                )
            except Exception as exc:
                self.logger.warning("Mail poll heartbeat finish failed: %s", exc.__class__.__name__)
        return results

    def _cleanup_expired_spool(self):
        """清理超过宽限期的孤立原件和可回收任务的过期原件，成功后更新引用。"""
        referenced = self.mail_jobs.referenced_raw_paths()
        # 原文先于任务记录写入，给新文件留出登记时间，避免并发清理误删。
        try:
            self.raw_spool.cleanup_orphans(referenced, grace_seconds=24 * 60 * 60)
        except (OSError, ValueError, RuntimeError) as exc:
            # 引用不可信时跳过孤儿清理，避免迁移中的文件被误删。收信仍继续。
            self.logger.warning("原件目录需要核对，本轮跳过孤儿清理：%s", type(exc).__name__)
        for job in self.mail_jobs.spool_cleanup_candidates(self.spool_retention_days):
            try:
                self.raw_spool.discard(job["raw_path"])
            except FileNotFoundError:
                pass
            except (OSError, ValueError, RuntimeError) as exc:
                self.logger.warning("原件清理失败，保留原引用：%s", type(exc).__name__)
                continue
            self.mail_jobs.record_raw_pruned(job["id"])

    async def process_job_email_async(self, email, job_id: str) -> JobStatus:
        """复用已完成的业务结果，或处理邮件并将落库状态映射为队列状态。"""
        # 平台通知常带有与发件人不同的回复地址，须在建单和地址核对之前排除。
        # 队列入口已在同次领取中判断过规则。直接调用此方法时仍需独立检查。
        if current_job_lease.get() is None and filter_reason(self.db.conn, email):
            return JobStatus.SKIPPED_PROMOTION
        # 进程可能在业务结果落库后、任务完成前退出。重跑时复用结果，避免重复回复。
        existing = self.db.get_email(email.message_id)
        if existing and existing["status"] in {
            "replied",
            "draft_ready",
            "escalated",
            "rejected",
            "skipped_self",
        }:
            if existing["status"] == "replied":
                return JobStatus.SENT
            if existing["status"] == "draft_ready":
                return JobStatus.DRAFT_READY
            return JobStatus.ESCALATED

        # 先建立业务记录。即使意图识别连续失败，客服仍可按发件人和主题找到原件。
        if not existing:
            self.db.open_ticket(email)
        # 单封处理返回成功也可能是转人工或生成草稿，任务状态以落库结果为准。
        await self._process_email_async(email, job_id=job_id)
        row = self.db.get_email(email.message_id)
        if not row:
            raise RuntimeError("邮件业务状态未落库")
        if row["status"] == "replied":
            return JobStatus.SENT
        if row["status"] == "draft_ready":
            return JobStatus.DRAFT_READY
        if row["status"] in {"escalated", "rejected", "skipped_self"}:
            return JobStatus.ESCALATED
        raise RuntimeError(f"邮件业务状态未完成: {row['status']}")

    async def _process_emails_concurrently(self, emails):
        """限制同时处理的邮件数，按输入顺序返回各封邮件的完成标记。"""
        semaphore = asyncio.Semaphore(self.max_concurrent)

        async def process_with_limit(email, index, total):
            """占用一个并发名额处理邮件，保留投递待确认和取消后的草稿状态。"""
            async with semaphore:
                _safe_print(f"\n[{index}/{total}] {email.subject[:60]} | {email.sender}")
                self.logger.info(f"开始处理邮件 [{index}/{total}]: {email.message_id}")
                try:
                    completed = await self._process_email_async(email)
                    self.logger.info(
                        f"邮件 {email.message_id} 处理{'成功' if completed else '失败'}"
                    )
                    return completed
                except DeliveryUncertainError:
                    # SMTP 可能已经接收。保留待确认决策，不能当作普通失败再次处理。
                    self.logger.warning("邮件 %s 发送结果待人工核实", email.message_id)
                    return False
                except DeliveryCancelledError:
                    # 兼容入口也需保留已恢复的草稿，禁止再执行失败回写。
                    row = self.db.get_email(email.message_id)
                    return bool(row and row["status"] == "draft_ready")
                except Exception as exc:
                    self._record_failure(email, exc)
                    _safe_print(f"处理失败，将保留未读以便重试: {exc}")
                    self.logger.error(f"邮件 {email.message_id} 处理异常: {exc}", exc_info=True)
                    return False

        tasks = [process_with_limit(email, i + 1, len(emails)) for i, email in enumerate(emails)]
        return await asyncio.gather(*tasks, return_exceptions=False)

    def _check_processing_lease(self, job_id: str):
        """如果当前协程持有任务租约，则核对其是否仍有权提交处理结果。"""
        # 兼容直接调用的同步、异步入口。队列任务需在耗时操作后确认仍有权继续。
        if current_job_lease.get() is not None:
            self.mail_jobs.assert_processing_lease(job_id)

    def _hold_ambiguous_address(self, email):
        """将地址有歧义的邮件转交人工，返回是否已拦截后续处理。"""
        reason = getattr(email, "address_error", "")
        if not reason:
            return False
        self.db.mark_processed(
            email.message_id,
            email.subject,
            email.sender,
            status="escalated",
            original_body=email.body_text,
            in_reply_to=email.in_reply_to,
            received_at=email.received_at,
        )
        self.db.update_status(email.message_id, "escalated", notes=reason)
        self._save_decision_trace(email, "escalated", blocking_reasons=["recipient_unverified"])
        return True

    async def _process_email_async(self, email, job_id: str = "") -> bool:
        """异步完成分流、起草与投递决策，返回成功也可能表示已转人工或生成草稿。"""
        self._check_processing_lease(job_id)
        if (not job_id and filter_reason(self.db.conn, email)) or self._hold_ambiguous_address(
            email
        ):
            return True
        if email.sender.lower() == self.config["mail"]["account"].lower():
            self.db.mark_processed(
                email.message_id,
                email.subject,
                email.sender,
                status="skipped_self",
                original_body=email.body_text,
                in_reply_to=email.in_reply_to,
                received_at=email.received_at,
            )
            self._save_decision_trace(email, "skipped_self", blocking_reasons=["self_message"])
            _safe_print("售后邮箱自身邮件，已跳过以防回复循环")
            self.logger.info(f"跳过自身邮件: {email.message_id}")
            return True
        # 队列任务已在入口检查最终状态，重试时仍需继续处理此前留下的 pending 记录。
        if not job_id and self.db.is_processed(email.message_id):
            _safe_print("已处理过，跳过")
            self.logger.info(f"邮件已处理过: {email.message_id}")
            return True

        # 本次诉求用于分类和检索，完整原文用于留档、分流与最终发送风险复核。
        current_body = current_request_body(email.body_text)
        intent = await self._retry_async(
            lambda: self.ai.analyze_intent_async(email.subject, current_body),
            "AI 意图分析",
            health_operation="intent",
        )
        intent = self._normalize_intent(intent, f"{email.subject}\n{email.body_text}")
        _safe_print(f"意图: {intent.intent} | 情绪: {intent.sentiment} | 紧急: {intent.urgency}")
        self.logger.info(
            f"意图分析完成: intent={intent.intent}, sentiment={intent.sentiment}, "
            f"urgency={intent.urgency}, needs_human={intent.needs_human}"
        )

        self.db.mark_processed(
            email.message_id,
            email.subject,
            email.sender,
            intent.intent,
            intent.sentiment,
            "pending",
            email.body_text,
            email.in_reply_to,
            received_at=email.received_at,
        )
        self.db.save_conversation(
            email.sender,
            email.message_id,
            "customer",
            f"[{email.subject}]\n{email.body_text[:2000]}",
        )

        (
            multimodal_observation,
            multimodal_context,
            media_count,
        ) = await self._prepare_multimodal_async(email)
        self._check_processing_lease(job_id)
        (
            stored_attachments,
            attachment_context,
            attachment_errors,
        ) = await self._prepare_attachments_async(email)
        self._check_processing_lease(job_id)

        # 先保留附件和图片分析结果供人工核查。命中转人工条件后，跳过检索与回复生成。
        if self._needs_human(intent, f"{email.subject}\n{email.body_text}"):
            self._save_decision_trace(
                email,
                "escalated",
                intent,
                media_count=media_count,
                blocking_reasons=["business_or_high_risk"],
            )
            self.db.update_status(email.message_id, "escalated", notes="业务或高风险问题")
            _safe_print("已转人工处理")
            self.logger.info(f"邮件 {email.message_id} 已转人工: 业务或高风险问题")
            return True
        if self._visual_requires_human(multimodal_observation, media_count):
            self._save_decision_trace(
                email,
                "escalated",
                intent,
                media_count=media_count,
                blocking_reasons=["visual_risk"],
                signals=["visual_risk"],
            )
            self.db.update_status(
                email.message_id,
                "escalated",
                notes="多模态识别发现高风险或低置信度关键信息，已转人工",
            )
            _safe_print("多模态识别发现高风险，已转人工处理")
            self.logger.info(f"邮件 {email.message_id} 多模态高风险，已转人工")
            return True

        # 异步翻译
        try:
            translated = await self._retry_async(
                lambda: self.ai.translate_for_retrieval_async(email.subject, current_body),
                "客户邮件中文翻译",
                health_operation="translation",
            )
        except Exception as exc:
            self._save_decision_trace(
                email,
                "escalated",
                intent,
                media_count=media_count,
                blocking_reasons=["translation_failed"],
            )
            self.db.update_status(
                email.message_id, "escalated", notes=f"未生成有效中文检索文本，已转人工：{exc}"
            )
            _safe_print(f"客户邮件未能转换为中文检索文本，已转人工处理: {exc}")
            self.logger.warning(f"邮件 {email.message_id} 翻译失败，已转人工: {exc}")
            return True

        evidence = self._retrieve_evidence(
            replace(email, body_text=current_body),
            intent,
            translated,
            multimodal_observation,
            stored_attachments,
            attachment_context,
        )
        knowledge = evidence.knowledge
        used_web_search = False
        # 仅当本地没有合格片段时尝试外部检索。若搜索无结果，仍可使用已匹配的产品资料。
        if not evidence.hit_count and self._can_use_web_search(intent, evidence.web_query):
            web_context, web_trace = await self._search_web_context_async(evidence.web_query)
            if web_context:
                knowledge = web_context
                evidence = replace(evidence, knowledge=web_context, trace=web_trace)
                used_web_search = True
                self.db.save_retrieval_trace(email.message_id, web_trace)
        if not knowledge:
            self._save_decision_trace(
                email,
                "escalated",
                intent,
                local_knowledge_hits=evidence.hit_count,
                used_web_search=used_web_search,
                media_count=media_count,
                blocking_reasons=["missing_knowledge"],
            )
            self.db.update_status(
                email.message_id,
                "escalated",
                notes=f"没有置信度达到 {evidence.min_confidence:.0%} 的直接知识依据，且无可用通用参考，已转人工",
            )
            _safe_print("没有足够知识依据或通用参考，已转人工处理")
            self.logger.info(f"邮件 {email.message_id} 无足够知识依据，已转人工")
            return True

        # 回复链只包含当前问题的历史往来，当前正文已作为独立参数传给模型。
        review = DraftReview.prepare(self, email, intent, evidence, external=used_web_search)
        history = "\n".join(
            f"[{row['role']}]: {row['content'][:500]}" for row in self.db.get_reply_history(email)
        )

        # 异步生成回复
        try:
            reply = await self._retry_async(
                lambda: self.ai.generate_reply_async(
                    email.subject,
                    current_body,
                    intent,
                    knowledge,
                    history=review.with_hints(history),
                    multimodal_context="\n".join(
                        filter(None, (multimodal_context, evidence.product_context))
                    ),
                    attachment_context=attachment_context,
                ),
                "AI 回复生成",
                health_operation="reply",
            )
        except Exception as exc:
            self._save_decision_trace(
                email,
                "escalated",
                intent,
                local_knowledge_hits=evidence.hit_count,
                used_web_search=used_web_search,
                media_count=media_count,
                blocking_reasons=["reply_generation_failed"],
            )
            self.db.update_status(
                email.message_id, "escalated", notes=f"AI 未生成有效回复，已转人工：{exc}"
            )
            _safe_print(f"AI 未生成有效回复，已转人工处理: {exc}")
            self.logger.warning(f"邮件 {email.message_id} 回复生成失败，已转人工: {exc}")
            return True

        self._check_processing_lease(job_id)
        # 意图白名单只做初筛。模式、证据来源和附件异常共同决定直接发送还是保存草稿。
        evidence, review_blocks = await asyncio.to_thread(review.verify, self.ai, reply)
        self._check_processing_lease(job_id)
        self.db.save_retrieval_trace(email.message_id, evidence.trace)
        allowed = intent.intent in self.config["workflow"]["auto_reply_types"]
        review_required = reply_requires_manual_review(
            intent,
            f"{email.subject}\n{email.body_text}",
            reply,
            translated["subject"],
            translated["body"],
            attachment_context,
            multimodal_context,
            attachment_texts=(a.extracted_text for a in stored_attachments),
        )
        can_auto_send = self._can_auto_send(
            allowed,
            used_web_search,
            media_count,
            multimodal_observation,
            attachment_errors,
            evidence.product_conflicts,
            review_required=review_required,
            review_blocks=review_blocks,
        )
        if can_auto_send:
            delivery_id = self.delivery.prepare_reply(
                job_id=job_id or None,
                business_message_id=email.message_id,
                recipient=email.sender,
                subject=email.subject,
                body=reply,
                in_reply_to=email.message_id,
                created_by="auto",
            )
            # SMTP 调用在工作线程中执行。结果不明时交由人工确认，避免重复投递。
            try:
                delivery_result = await asyncio.to_thread(self.delivery.send_prepared, delivery_id)
            except AutomaticDeliveryPaused:
                self._record_paused_reply(
                    email, intent, evidence, used_web_search, media_count, delivery_id
                )
                return True
            if delivery_result.outcome == SmtpOutcome.SAFE_FAILURE:
                raise RuntimeError(f"SMTP 自动回复尚未发送: {delivery_result.detail}")
            if delivery_result.outcome == SmtpOutcome.UNCERTAIN:
                self._save_decision_trace(
                    email,
                    "awaiting_confirmation",
                    intent,
                    local_knowledge_hits=evidence.hit_count,
                    used_web_search=used_web_search,
                    media_count=media_count,
                    blocking_reasons=["smtp_uncertain"],
                    delivery_id=delivery_id,
                )
                raise DeliveryUncertainError("SMTP 发送结果未知，等待人工确认")
            self._save_decision_trace(
                email,
                "auto_sent",
                intent,
                delivery_id=delivery_id,
                local_knowledge_hits=evidence.hit_count,
                used_web_search=used_web_search,
                media_count=media_count,
            )
            self.db.update_status(
                email.message_id,
                "replied",
                reply,
                notes="使用 Tavily 行业通用参考自动发送" if used_web_search else "",
                delivery_id=delivery_id,
            )
            # 投递确认事务已保存实际发出的正文，草稿及未确认投递不写客服历史。
            _safe_print(f"自动回复已发送，主题: {self.sender.build_reply_subject(email.subject)}")
            self.logger.info(f"邮件 {email.message_id} 自动回复已发送")
            return True

        path = self.sender.save_draft(
            email.sender,
            email.subject,
            reply,
            self.draft_dir,
            message_id=email.message_id,
        )
        self._save_decision_trace(
            email,
            "draft_ready",
            intent,
            local_knowledge_hits=evidence.hit_count,
            used_web_search=used_web_search,
            media_count=media_count,
            blocking_reasons=self._draft_blocking_reasons(
                allowed,
                multimodal_observation,
                media_count,
                used_web_search,
                attachment_errors,
                evidence.product_conflicts,
                review_required=review_required,
                review_blocks=review_blocks,
            ),
        )
        self.db.update_status(
            email.message_id,
            "draft_ready",
            reply,
            path,
            notes="使用 Tavily 行业通用参考生成草稿" if used_web_search else "",
        )
        _safe_print(f"待审核草稿已保存: {path}")
        self.logger.info(f"邮件 {email.message_id} 草稿已生成: {path}")
        return True

    def _process_email(self, email) -> bool:
        """兼容同步调用，按同一审核策略处理单封邮件并保存结果。"""
        self.logger.info(f"开始同步处理邮件: {email.message_id}")
        if filter_reason(self.db.conn, email) or self._hold_ambiguous_address(email):
            return True
        if email.sender.lower() == self.config["mail"]["account"].lower():
            self.db.mark_processed(
                email.message_id,
                email.subject,
                email.sender,
                status="skipped_self",
                original_body=email.body_text,
                in_reply_to=email.in_reply_to,
                received_at=email.received_at,
            )
            self._save_decision_trace(email, "skipped_self", blocking_reasons=["self_message"])
            _safe_print("售后邮箱自身邮件，已跳过以防回复循环")
            self.logger.info(f"跳过自身邮件: {email.message_id}")
            return True
        if self.db.is_processed(email.message_id):
            _safe_print("已处理过，跳过")
            self.logger.info(f"邮件已处理过: {email.message_id}")
            return True

        # 同步入口也只向模型传递本次提问，投递前再对整封邮件检查风险。
        current_body = current_request_body(email.body_text)
        intent = self._retry(
            lambda: self.ai.analyze_intent(email.subject, current_body),
            "AI 意图分析",
            health_operation="intent",
        )
        intent = self._normalize_intent(intent, f"{email.subject}\n{email.body_text}")
        _safe_print(f"意图: {intent.intent} | 情绪: {intent.sentiment} | 紧急: {intent.urgency}")
        self.logger.info(f"意图分析完成: intent={intent.intent}, sentiment={intent.sentiment}")

        self.db.mark_processed(
            email.message_id,
            email.subject,
            email.sender,
            intent.intent,
            intent.sentiment,
            "pending",
            email.body_text,
            email.in_reply_to,
            received_at=email.received_at,
        )
        self.db.save_conversation(
            email.sender,
            email.message_id,
            "customer",
            f"[{email.subject}]\n{email.body_text[:2000]}",
        )

        multimodal_observation, multimodal_context, media_count = self._prepare_multimodal(email)
        stored_attachments, attachment_context, attachment_errors = self._prepare_attachments(email)

        if self._needs_human(intent, f"{email.subject}\n{email.body_text}"):
            self._save_decision_trace(
                email,
                "escalated",
                intent,
                media_count=media_count,
                blocking_reasons=["business_or_high_risk"],
            )
            self.db.update_status(email.message_id, "escalated", notes="业务或高风险问题")
            _safe_print("已转人工处理")
            self.logger.info(f"邮件 {email.message_id} 已转人工")
            return True
        if self._visual_requires_human(multimodal_observation, media_count):
            self._save_decision_trace(
                email,
                "escalated",
                intent,
                media_count=media_count,
                blocking_reasons=["visual_risk"],
                signals=["visual_risk"],
            )
            self.db.update_status(
                email.message_id,
                "escalated",
                notes="多模态识别发现高风险或低置信度关键信息，已转人工",
            )
            _safe_print("多模态识别发现高风险，已转人工处理")
            self.logger.info(f"邮件 {email.message_id} 多模态高风险，已转人工")
            return True

        try:
            translated = self._retry(
                lambda: self.ai.translate_for_retrieval(email.subject, current_body),
                "客户邮件中文翻译",
                health_operation="translation",
            )
        except Exception as exc:
            self._save_decision_trace(
                email,
                "escalated",
                intent,
                media_count=media_count,
                blocking_reasons=["translation_failed"],
            )
            self.db.update_status(
                email.message_id, "escalated", notes=f"未生成有效中文检索文本，已转人工：{exc}"
            )
            _safe_print(f"客户邮件未能转换为中文检索文本，已转人工处理: {exc}")
            self.logger.warning(f"邮件 {email.message_id} 翻译失败，已转人工: {exc}")
            return True

        evidence = self._retrieve_evidence(
            replace(email, body_text=current_body),
            intent,
            translated,
            multimodal_observation,
            stored_attachments,
            attachment_context,
        )
        knowledge = evidence.knowledge
        used_web_search = False
        if not evidence.hit_count and self._can_use_web_search(intent, evidence.web_query):
            web_context, web_trace = self._search_web_context(evidence.web_query)
            if web_context:
                knowledge = web_context
                evidence = replace(evidence, knowledge=web_context, trace=web_trace)
                used_web_search = True
                self.db.save_retrieval_trace(email.message_id, web_trace)
        if not knowledge:
            self._save_decision_trace(
                email,
                "escalated",
                intent,
                local_knowledge_hits=evidence.hit_count,
                used_web_search=used_web_search,
                media_count=media_count,
                blocking_reasons=["missing_knowledge"],
            )
            self.db.update_status(
                email.message_id,
                "escalated",
                notes=f"没有置信度达到 {evidence.min_confidence:.0%} 的直接知识依据，且无可用通用参考，已转人工",
            )
            _safe_print("没有足够知识依据或通用参考，已转人工处理")
            self.logger.info(f"邮件 {email.message_id} 无足够知识依据，已转人工")
            return True
        review = DraftReview.prepare(self, email, intent, evidence, external=used_web_search)
        history = "\n".join(
            f"[{row['role']}]: {row['content'][:500]}" for row in self.db.get_reply_history(email)
        )
        try:
            reply = self._retry(
                lambda: self.ai.generate_reply(
                    email.subject,
                    current_body,
                    intent,
                    knowledge,
                    history=review.with_hints(history),
                    multimodal_context="\n".join(
                        filter(None, (multimodal_context, evidence.product_context))
                    ),
                    attachment_context=attachment_context,
                ),
                "AI 回复生成",
                health_operation="reply",
            )
        except Exception as exc:
            self._save_decision_trace(
                email,
                "escalated",
                intent,
                local_knowledge_hits=evidence.hit_count,
                used_web_search=used_web_search,
                media_count=media_count,
                blocking_reasons=["reply_generation_failed"],
            )
            self.db.update_status(
                email.message_id, "escalated", notes=f"AI 未生成有效回复，已转人工：{exc}"
            )
            _safe_print(f"AI 未生成有效回复，已转人工处理: {exc}")
            self.logger.warning(f"邮件 {email.message_id} 回复生成失败，已转人工: {exc}")
            return True

        evidence, review_blocks = review.verify(self.ai, reply)
        self.db.save_retrieval_trace(email.message_id, evidence.trace)
        allowed = intent.intent in self.config["workflow"]["auto_reply_types"]
        review_required = reply_requires_manual_review(
            intent,
            f"{email.subject}\n{email.body_text}",
            reply,
            translated["subject"],
            translated["body"],
            attachment_context,
            multimodal_context,
            attachment_texts=(a.extracted_text for a in stored_attachments),
        )
        can_auto_send = self._can_auto_send(
            allowed,
            used_web_search,
            media_count,
            multimodal_observation,
            attachment_errors,
            evidence.product_conflicts,
            review_required=review_required,
            review_blocks=review_blocks,
        )
        if can_auto_send:
            # 同步入口没有队列任务 ID，仍需通过投递记录拦截同一来信的重复发送。
            delivery_id = self.delivery.prepare_reply(
                job_id=None,
                business_message_id=email.message_id,
                recipient=email.sender,
                subject=email.subject,
                body=reply,
                in_reply_to=email.message_id,
                created_by="auto",
            )
            try:
                delivery_result = self.delivery.send_prepared(delivery_id)
            except AutomaticDeliveryPaused:
                self._record_paused_reply(
                    email, intent, evidence, used_web_search, media_count, delivery_id
                )
                return True
            if delivery_result.outcome == SmtpOutcome.SAFE_FAILURE:
                raise RuntimeError(f"SMTP 自动回复尚未发送: {delivery_result.detail}")
            if delivery_result.outcome == SmtpOutcome.UNCERTAIN:
                self._save_decision_trace(
                    email,
                    "awaiting_confirmation",
                    intent,
                    local_knowledge_hits=evidence.hit_count,
                    used_web_search=used_web_search,
                    media_count=media_count,
                    blocking_reasons=["smtp_uncertain"],
                    delivery_id=delivery_id,
                )
                raise DeliveryUncertainError("SMTP 发送结果未知，等待人工确认")
            self._save_decision_trace(
                email,
                "auto_sent",
                intent,
                delivery_id=delivery_id,
                local_knowledge_hits=evidence.hit_count,
                used_web_search=used_web_search,
                media_count=media_count,
            )
            self.db.update_status(
                email.message_id,
                "replied",
                reply,
                notes="使用 Tavily 行业通用参考自动发送" if used_web_search else "",
                delivery_id=delivery_id,
            )
            _safe_print(f"自动回复已发送，主题: {self.sender.build_reply_subject(email.subject)}")
            self.logger.info(f"邮件 {email.message_id} 自动回复已发送")
            return True

        path = self.sender.save_draft(
            email.sender,
            email.subject,
            reply,
            self.draft_dir,
            message_id=email.message_id,
        )
        self._save_decision_trace(
            email,
            "draft_ready",
            intent,
            local_knowledge_hits=evidence.hit_count,
            used_web_search=used_web_search,
            media_count=media_count,
            blocking_reasons=self._draft_blocking_reasons(
                allowed,
                multimodal_observation,
                media_count,
                used_web_search,
                attachment_errors,
                evidence.product_conflicts,
                review_required=review_required,
                review_blocks=review_blocks,
            ),
        )
        self.db.update_status(
            email.message_id,
            "draft_ready",
            reply,
            path,
            notes="使用 Tavily 行业通用参考生成草稿" if used_web_search else "",
        )
        _safe_print(f"待审核草稿已保存: {path}")
        self.logger.info(f"邮件 {email.message_id} 草稿已生成: {path}")
        return True

    def _retrieve_evidence(
        self,
        email,
        intent,
        translated,
        observation,
        attachments,
        attachment_context,
        *,
        save_trace: bool = True,
    ) -> MailEvidence:
        """刷新本地知识和产品索引并保存检索记录，检索期间资料变化时要求重试。"""
        # Web 管理端与常驻收件进程各自持有检索器。产品记录必须跟随本轮本地索引。
        refresh = getattr(self.retriever, "refresh_local", None)
        if refresh:
            current = refresh()
            if getattr(self, "_product_store", None) is not current:
                self.product_index = (
                    ProductIndex.from_knowledge(current.knowledge_dir)
                    if self.config.get("product_index", {}).get("enabled", True)
                    else ProductIndex()
                )
                # 当前产品索引所对应的本地知识库实例，用于判断是否需要重新加载。
                self._product_store = current
        retrieval = MailRetrieval(
            retriever=self.retriever,
            extract_identifiers=self.kb.store._identifiers,
            product_index=getattr(self, "product_index", None),
            top_k=self.top_k,
            min_confidence=float(self.config.get("rag", {}).get("min_confidence", 0.75)),
        )
        evidence = retrieval.retrieve(
            email, intent.intent, translated, observation, attachments, attachment_context
        )
        if refresh and not current.is_current():
            raise RuntimeError("检索期间知识资料已更新，请重试以读取同一版本")
        self.logger.info(f"知识检索完成: 找到 {evidence.hit_count} 条符合阈值的知识")
        # 人工起草先在内存中生成结果，审核版本复查通过后再与草稿一起落库。
        if save_trace:
            self.db.save_retrieval_trace(email.message_id, evidence.trace)
        return evidence

    def _record_failure(self, email, exc):
        """补齐邮件档案并登记处理失败的决策和异常。"""
        if not self.db.get_email(email.message_id):
            self.db.mark_processed(
                email.message_id,
                email.subject,
                email.sender,
                status="failed",
                original_body=email.body_text,
                in_reply_to=email.in_reply_to,
                received_at=email.received_at,
            )
        self._save_decision_trace(email, "failed", blocking_reasons=["processing_failure"])
        self.db.mark_failed(email.message_id, str(exc))

    def _record_paused_reply(
        self, email, intent, evidence, used_web_search, media_count, delivery_id
    ):
        """自动投递被撤回时，将处理依据补记为半自动审核。"""
        # 投递事务已保存回复正文和任务状态。这里只补充审核依据，避免覆盖并发的人工编辑。
        self.mode = "semi_auto"
        self._save_decision_trace(
            email,
            "draft_ready",
            intent,
            local_knowledge_hits=evidence.hit_count,
            used_web_search=used_web_search,
            media_count=media_count,
            blocking_reasons=["semi_auto_mode"],
            delivery_id=delivery_id,
        )

    def _save_decision_trace(
        self,
        email,
        action: str,
        intent=None,
        local_knowledge_hits: int = 0,
        used_web_search: bool = False,
        media_count: int = 0,
        blocking_reasons=None,
        signals=None,
        delivery_id: str = "",
    ):
        """只保存分类、计数及决策依据，不记录客户正文或模型推理内容。"""
        auto_reply_types = self.config.get("workflow", {}).get("auto_reply_types", [])
        known_intents = set(auto_reply_types)
        known_intents.update(self.config.get("workflow", {}).get("always_human_types", []))
        known_intents.update(self.web_search_config.get("allowed_intents", []))
        known_intents.update({"其他", "其他技术问题", "unknown"})
        intent_name = getattr(intent, "intent", "unknown")
        trace_signals = list(signals or [])
        if used_web_search:
            trace_signals.append("web_search_fallback")
        if media_count:
            trace_signals.append("media_present")
        if getattr(email, "attachments", []):
            trace_signals.append("attachments_present")
        self.db.save_decision_trace(
            email.message_id,
            build_decision_trace(
                action=action,
                # 并发任务可能在本封邮件等待 SMTP 回执时刷新了全局模式。
                mode="full_auto" if action in {"auto_sent", "awaiting_confirmation"} else self.mode,
                intent=intent_name,
                sentiment=getattr(intent, "sentiment", "unknown"),
                urgency=getattr(intent, "urgency", "unknown"),
                auto_allowed_intent=intent_name in auto_reply_types,
                local_knowledge_hits=local_knowledge_hits,
                used_web_search=used_web_search,
                media_count=media_count,
                attachment_count=len(getattr(email, "attachments", [])),
                known_intents=known_intents,
                blocking_reasons=blocking_reasons,
                signals=list(dict.fromkeys(trace_signals)),
            ),
            delivery_id=delivery_id,
        )

    def _draft_blocking_reasons(
        self,
        allowed: bool,
        observation,
        media_count: int,
        used_web_search: bool = False,
        attachment_errors: list[str] | None = None,
        product_conflicts: list[str] | None = None,
        *,
        review_required: bool = False,
        review_blocks: list[str] | None = None,  # 复核未通过、结果缺失或参考了历史案例
    ) -> list[str]:
        """汇总业务风险、检索来源、媒体附件和产品冲突导致的自动发信限制。"""
        # 发送决策与审核页共用同一组检查，避免页面遗漏实际阻断原因。
        reasons = []
        if review_required:
            reasons.append("business_or_high_risk")
        if not allowed:
            reasons.append("intent_not_auto_allowed")
        if getattr(observation, "errors", []):
            reasons.append("media_processing_error")
        if media_count and self._visual_requires_human(observation, media_count):
            reasons.append("visual_risk")
        if used_web_search and not self.web_search_config.get("auto_send_low_risk", False):
            reasons.append("web_search_auto_send_disabled")
        if attachment_errors:
            reasons.append("attachment_processing_error")
        if product_conflicts:
            reasons.extend(product_conflicts)
        if review_blocks:
            reasons.extend(review_blocks)
        return reasons

    def _health_success(self, component, operation, *, provider="", metadata=None):
        """在监控可用时登记一次成功的组件操作。"""
        reporter = getattr(self, "health_reporter", None)
        if reporter:
            reporter.success(component, operation, provider=provider, metadata=metadata)

    def _health_failure(self, component, operation, exc, *, provider="", metadata=None):
        """记录失败并返回脱敏错误码，未启用监控时返回通用错误码。"""
        reporter = getattr(self, "health_reporter", None)
        if not reporter:
            return "unexpected_error"
        classified = reporter.failure(
            component, operation, exc, provider=provider, metadata=metadata
        )
        return classified.code

    def _ai_provider(self):
        """读取用于按服务商归类模型健康事件的配置名称。"""
        return str(getattr(self, "config", {}).get("ai", {}).get("provider", ""))

    def _retry(self, operation, name: str, attempts: int = 3, health_operation: str | None = None):
        """按指数退避重试同步模型操作，耗尽尝试次数后抛出异常。"""
        # 这里重试的是单次模型操作。整封邮件的重试次数和等待时间由 MailJobWorker 管理。
        last_error = None
        logger = get_logger("email_agent")
        for attempt in range(1, attempts + 1):
            try:
                result = operation()
                if health_operation:
                    self._health_success(
                        "llm",
                        health_operation,
                        provider=self._ai_provider(),
                        metadata={"attempts": attempt},
                    )
                return result
            except Exception as exc:
                last_error = exc
                if attempt < attempts:
                    delay = 2 ** (attempt - 1)
                    _safe_print(f"{name}失败，第 {attempt} 次重试将在 {delay} 秒后进行")
                    logger.warning(f"{name}失败，第 {attempt} 次重试将在 {delay} 秒后进行: {exc}")
                    time.sleep(delay)
        if health_operation:
            self._health_failure(
                "llm",
                health_operation,
                last_error,
                provider=self._ai_provider(),
                metadata={"attempts": attempts},
            )
        logger.error(f"{name}连续失败: {last_error}")
        raise RuntimeError(f"{name}连续失败: {last_error}") from last_error

    async def _retry_async(
        self, operation, name: str, attempts: int = 3, health_operation: str | None = None
    ):
        """异步重试单次模型操作，在两次尝试之间按指数递增等待秒数。"""
        last_error = None
        logger = get_logger("email_agent")
        for attempt in range(1, attempts + 1):
            try:
                # 每次尝试都重新调用 operation 生成协程，避免重复等待已执行过的协程。
                result = await operation()
                if health_operation:
                    self._health_success(
                        "llm",
                        health_operation,
                        provider=self._ai_provider(),
                        metadata={"attempts": attempt},
                    )
                return result
            except Exception as exc:
                last_error = exc
                if attempt < attempts:
                    delay = 2 ** (attempt - 1)
                    _safe_print(f"{name}失败，第 {attempt} 次重试将在 {delay} 秒后进行")
                    logger.warning(f"{name}失败，第 {attempt} 次重试将在 {delay} 秒后进行: {exc}")
                    await asyncio.sleep(delay)
        # 仅在重试耗尽后上报一次失败，避免把同一操作的多次尝试计作多次故障。
        if health_operation:
            self._health_failure(
                "llm",
                health_operation,
                last_error,
                provider=self._ai_provider(),
                metadata={"attempts": attempts},
            )
        logger.error(f"{name}连续失败: {last_error}")
        raise RuntimeError(f"{name}连续失败: {last_error}") from last_error

    @staticmethod
    def _web_search_query(query: RetrievalQuery) -> str:
        """从查询字段提取允许发送到外部搜索服务的公开技术词。"""
        return public_search_text(query.subject, query.text, *query.keywords, *query.identifiers)

    def _search_web_context(self, query: RetrievalQuery) -> tuple[str, dict]:
        """筛选与问题相关的外部参考并返回检索记录，无可用结果时正文为空。"""
        search_query = self._web_search_query(query)
        trace = {
            "mode": "web_search_fallback",
            "provider": TavilyWebSearchClient.PROVIDER,
            "query": search_query,
            "hits": [],
        }
        if not search_query:
            return "", {**trace, "degraded_reason": "没有可公开检索的技术词，已跳过外部搜索"}
        try:
            results = self.web_search.search(search_query)
        except Exception:
            # 第三方异常可能回显请求内容和凭据，不写入日志或邮件审计记录。
            self.logger.warning("Tavily Web Search 请求失败")
            return "", {**trace, "degraded_reason": "Tavily Web Search 请求失败"}
        if not results:
            return "", {**trace, "degraded_reason": "Tavily 未返回可用参考"}
        references = []
        hits = []
        for result in results:
            relevance = MailRetrieval.external_relevance(search_query, result.title, result.snippet)
            if relevance <= 0:
                continue
            index = len(references) + 1
            references.append(
                f"[External general reference {index} | {result.title} | {result.url}]\n{result.snippet}"
            )
            hits.append(
                {
                    "source": result.url,
                    "section": result.title,
                    "score": relevance,
                    "external": True,
                }
            )
        return "\n\n---\n\n".join(references), {
            **trace,
            "degraded_reason": (
                "本地知识不足，使用 Tavily 通用技术参考" if hits else "无相关且可用的外部技术参考"
            ),
            "hits": hits,
        }

    def _can_use_web_search(self, intent, query: RetrievalQuery) -> bool:
        """根据服务可用性、意图、紧急程度及公开查询内容判断是否允许联网。"""
        if not self.web_search.available or intent.sentiment == "angry" or intent.urgency == "high":
            return False
        if intent.intent not in set(self.web_search_config.get("allowed_intents", [])):
            return False
        # 客户原文已在分流阶段检查。外搜前再检查翻译后的问题，不将图片标签当作操作诉求。
        return not requires_manual_review(f"{query.subject}\n{query.text}") and bool(
            self._web_search_query(query)
        )

    async def _search_web_context_async(self, query: RetrievalQuery) -> tuple[str, dict]:
        """在线程中执行阻塞式外部搜索，返回参考正文和检索记录。"""
        # 搜索客户端是同步的。复用相同的脱敏、失败降级和审计逻辑，避免阻塞事件循环。
        return await asyncio.to_thread(self._search_web_context, query)

    def _multimodal_enabled(self) -> bool:
        """判断是否启用图片与视频分析，未配置时默认关闭。"""
        return bool(self.config.get("multimodal", {}).get("enabled", False))

    async def _prepare_multimodal_async(self, email):
        """保存媒体并异步分析，返回识别结果、上下文和已保存的媒体数。"""
        if not self._multimodal_enabled() or not getattr(email, "media", []):
            return None, "", 0
        stored, storage_errors = self.media_storage.save(email.message_id, email.media)
        manifest = self.media_storage.manifest(stored)
        # 先登记已保存的媒体，识别异常时审核页仍能找到原始文件。
        self.db.save_media_manifest(email.message_id, manifest)
        try:
            observation = await self.multimodal_analyzer.analyze_async(
                email.subject, email.body_text, stored
            )
        except Exception as exc:
            self._health_failure(
                "multimodal",
                "analysis",
                exc,
                provider=str(self.config.get("multimodal", {}).get("provider", "")),
            )
            raise
        if storage_errors:
            observation.errors.extend(storage_errors)
        self._report_multimodal_health(observation)
        trace = self._multimodal_trace(observation)
        self.db.save_multimodal_trace(email.message_id, trace)
        return observation, format_multimodal_context(observation), len(stored)

    def _prepare_multimodal(self, email):
        """同步保存并分析媒体，记录文件清单、识别结果和健康事件。"""
        if not self._multimodal_enabled() or not getattr(email, "media", []):
            return None, "", 0
        stored, storage_errors = self.media_storage.save(email.message_id, email.media)
        manifest = self.media_storage.manifest(stored)
        self.db.save_media_manifest(email.message_id, manifest)
        try:
            observation = self.multimodal_analyzer.analyze(email.subject, email.body_text, stored)
        except Exception as exc:
            self._health_failure(
                "multimodal",
                "analysis",
                exc,
                provider=str(self.config.get("multimodal", {}).get("provider", "")),
            )
            raise
        if storage_errors:
            observation.errors.extend(storage_errors)
        self._report_multimodal_health(observation)
        trace = self._multimodal_trace(observation)
        self.db.save_multimodal_trace(email.message_id, trace)
        return observation, format_multimodal_context(observation), len(stored)

    def _report_multimodal_health(self, observation):
        """根据媒体保存与识别错误上报分析结果。"""
        provider = str(self.config.get("multimodal", {}).get("provider", ""))
        if getattr(observation, "errors", []):
            self._health_failure(
                "multimodal",
                "analysis",
                RuntimeError("multimodal_analysis_failed"),
                provider=provider,
            )
        else:
            self._health_success("multimodal", "analysis", provider=provider)

    async def _prepare_attachments_async(self, email):
        """在线程中保存附件并提取文本，避免阻塞其他邮件处理。"""
        return await asyncio.to_thread(self._prepare_attachments, email)

    def _prepare_attachments(self, email):
        """保存附件及清单，返回已存文件、限长文本和需要审核的错误。"""
        attachments = getattr(email, "attachments", [])
        if not attachments:
            return [], "", []
        stored, storage_errors = self.attachment_storage.save(email.message_id, attachments)
        self.db.save_attachment_manifest(email.message_id, self.attachment_storage.manifest(stored))
        # 未提取、解码不完整或超限的内容均需人工核对，可读部分仍用于起草。
        errors = list(storage_errors)
        for item in stored:
            if (
                item.extraction_status != "extracted"
                or item.extraction_error
                or not item.extracted_text.strip()
            ):
                errors.append(f"{item.filename}: {item.extraction_error or '附件缺少可核对的正文'}")
        configured_limit = self.config.get("attachments", {}).get("max_extracted_chars", 12000)
        max_chars = max(0, int(configured_limit))
        # 多取一个字符区分“恰好填满”和“整封邮件的上下文已被截断”。
        context = format_attachment_context(stored, max_chars + 1)
        if len(context) > max_chars:
            errors.append("附件合计长度超过上下文上限，需人工核对原文")
        return stored, context[:max_chars], errors

    @staticmethod
    def _multimodal_trace(observation) -> dict:
        """将识别数据转换为可持久化的字典，无结果时返回空字典。"""
        if not observation:
            return {}
        return asdict(observation)

    @staticmethod
    def _visual_requires_human(observation, media_count: int = 0) -> bool:
        """从媒体风险信号中识别需人工核对的硬件隐患或高风险操作。"""
        if not observation:
            return False
        risk_text = " ".join(observation.risk_signals).lower()
        high_risk_terms = (
            "smoke",
            "burn",
            "burnt",
            "melt",
            "fire",
            "water",
            "liquid",
            "corrosion",
            "exposed",
            "wiring",
            "disassembly",
            "open casing",
            "pcb",
            "firmware",
            "factory reset",
            "data deletion",
            "voltage",
            "poe power",
            "冒烟",
            "烧",
            "烧毁",
            "熔化",
            "进水",
            "液体",
            "腐蚀",
            "裸线",
            "拆机",
            "开壳",
            "电路板",
            "固件",
            "恢复出厂",
            "数据删除",
            "电压",
            "供电",
        )
        if any(term in risk_text for term in high_risk_terms):
            return True
        return False

    def _refresh_workflow_mode(self):
        """工作台和常驻收件程序各自持有实例，模式以已提交的数据库设置为准。"""
        db = getattr(self, "db", None)
        if db is None:
            return
        default = getattr(self, "config", {}).get("workflow", {}).get("mode", "semi_auto")
        try:
            mode = db.get_setting("workflow_mode", default)
        except sqlite3.Error:
            self.logger.warning("读取发送模式失败，本次只允许生成待审核草稿")
            mode = "semi_auto"
        # 当前发送模式，仅显式配置 full_auto 时允许继续评估自动发送。
        self.mode = "full_auto" if mode == "full_auto" else "semi_auto"

    def _can_auto_send(
        self,
        allowed: bool,
        used_web_search: bool,
        media_count: int = 0,
        multimodal_observation=None,
        attachment_errors: list[str] | None = None,
        product_conflicts: list[str] | None = None,
        *,
        review_required: bool = False,
        review_blocks: list[str] | None = None,  # 复核未通过、结果缺失或参考了历史案例
    ) -> bool:
        """重新读取工作台模式，仅在全自动且没有阻断原因时允许自动发送。"""
        # 模型生成可能耗时较长，每封邮件做决定时都要重新检查模式。
        self._refresh_workflow_mode()
        return self.mode == "full_auto" and not self._draft_blocking_reasons(
            allowed,
            multimodal_observation,
            media_count,
            used_web_search,
            attachment_errors,
            product_conflicts,
            review_required=review_required,
            review_blocks=review_blocks,
        )

    def _normalize_intent(self, intent, message_text: str):
        """在有有效分类信息且规则允许时，将其他意图原地细分为其他技术问题。"""
        # 分类解析失败时会返回没有摘要和关键词的“其他”，不能自动归入低风险技术类。
        if intent.intent != "其他" or not (intent.summary or intent.keywords):
            return intent
        low_risk_intents = set(self.web_search_config.get("allowed_intents", []))
        if "其他技术问题" not in low_risk_intents or requires_direct_handoff(message_text):
            return intent
        intent.intent = "其他技术问题"
        return intent

    def _needs_human(self, intent, message_text: str = "") -> bool:
        """判断是否应在起草前直接转人工，通过此检查仍须单独核验发送权限。"""
        # 强制转人工类型、愤怒和高紧急度优先于低风险类别的放行规则。
        if (
            intent.intent == "其他"
            or intent.intent in self.config["workflow"]["always_human_types"]
        ):
            return True
        if intent.sentiment == "angry" or intent.urgency == "high":
            return True
        # 即便模型只识别出技术诉求，也要拦截同一封邮件中的退款、升级等请求。
        if requires_direct_handoff(message_text):
            return True
        # 允许继续检索并生成草稿。模型的人工审核标记在自动发送前仍然生效。
        if intent.intent in self.web_search_config.get("allowed_intents", []):
            return False
        return intent.needs_human

    def list_drafts(self):
        """在命令行列出待审核邮件及其草稿路径。"""
        rows = self.db.get_pending_drafts()
        if not rows:
            _safe_print("没有待审核草稿")
            return
        _safe_print(f"待审核草稿: {len(rows)}")
        for row in rows:
            _safe_print(
                f"{row['message_id']} | {row['sender']} | {row['subject']} | {row['draft_path']}"
            )

    def review_draft(self, message_id: str):
        """在命令行依次展示原邮件和当前回复草稿。"""
        row = self._require_draft(message_id)
        _safe_print(f"ID: {row['message_id']}\n发件人: {row['sender']}\n原主题: {row['subject']}")
        _safe_print(f"回复主题: {self.sender.build_reply_subject(row['subject'])}")
        _safe_print(f"状态: {row['status']}\n草稿文件: {row['draft_path']}\n")
        _safe_print("客户原文:\n" + (row["original_body"] or "(无正文)"))
        _safe_print("\n回复草稿:\n" + self._draft_body(row))

    def edit_draft(self, message_id: str, body_file: str):
        """读取 UTF-8 正文文件并保存为指定邮件的新草稿。"""
        path = self.review.edit(message_id, Path(body_file).read_text(encoding="utf-8"))
        _safe_print(f"草稿已更新: {path}")

    def approve_draft(self, message_id: str):
        """通过命令行批准当前草稿并立即提交投递。"""
        row = self.review.require_draft(message_id)
        self.review.approve(message_id)
        _safe_print(f"发送成功，主题: {self.sender.build_reply_subject(row['subject'])}")

    def reject_draft(self, message_id: str, reason: str = "人工拒绝"):
        """登记人工拒绝原因并终止该草稿的发送流程。"""
        self.review.reject(message_id, reason)
        _safe_print("草稿已拒绝，不会发送")

    def show_stats(self):
        """在命令行按处理状态显示邮件数量。"""
        rows = self.db.get_stats()
        if not rows:
            _safe_print("暂无处理记录")
        for row in rows:
            _safe_print(f"{row['status']}: {row['count']}")

    def _require_draft(self, message_id: str):
        """取得仍允许审核的草稿，已登记投递或状态变化时拒绝操作。"""
        return self.review.require_draft(message_id)

    def _draft_body(self, row) -> str:
        """读取审核人可见的当前回复正文。"""
        return self.review.draft_body(row)

    def install_task(self):
        """安装邮件处理和独立监控两个 Windows 计划任务。"""
        if sys.platform != "win32":
            raise RuntimeError("自动安装目前仅支持 Windows")
        python = Path(sys.executable).resolve()
        pythonw = python.with_name("pythonw.exe")
        if not pythonw.is_file():
            raise RuntimeError(f"找不到后台解释器: {pythonw}")
        script = get_project_paths().root / "main.py"
        interval = self.config.get("monitoring", {}).get("interval_minutes", 5)
        WindowsTaskManager(interval_minutes=interval).install_pair(pythonw, script)
        _safe_print("计划任务已安装：邮件处理与运行监控均每 5 分钟无窗口执行")

    def remove_task(self):
        """尝试移除 Windows 的收件和监控计划任务。"""
        if sys.platform != "win32":
            raise RuntimeError("自动移除目前仅支持 Windows")
        result = WindowsTaskManager().remove_pair()
        if not result["ok"]:
            self.logger.warning("部分计划任务原本不存在或移除失败")
        _safe_print("邮件处理与运行监控计划任务已执行移除")

    def install_web_task(self):
        """注册当前用户登录启动项，并立即无窗口启动本机 Web 审核界面。"""
        if sys.platform != "win32":
            raise RuntimeError("自动安装目前仅支持 Windows")
        pythonw = Path(sys.executable).resolve().with_name("pythonw.exe")
        web_script = get_project_paths().root / "web_app.py"
        if not pythonw.is_file():
            raise RuntimeError(f"找不到后台解释器: {pythonw}")
        task_command = f'"{pythonw}" "{web_script}"'
        result = subprocess.run(
            [
                "reg",
                "add",
                r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run",
                "/v",
                "EmailAIAgentReviewWeb",
                "/t",
                "REG_SZ",
                "/d",
                task_command,
                "/f",
            ],
            capture_output=True,
            text=True,
            encoding="gbk",
            errors="replace",
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        creation_flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS
        subprocess.Popen(
            [str(pythonw), str(web_script)],
            cwd=str(web_script.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creation_flags,
            close_fds=True,
        )
        _safe_print("Web 审核后台已注册为登录自启并启动：http://127.0.0.1:8765")

    def remove_web_task(self):
        """取消当前用户的登录自启并尝试停止本项目的后台审核进程。"""
        if sys.platform != "win32":
            raise RuntimeError("自动移除目前仅支持 Windows")
        result = subprocess.run(
            [
                "reg",
                "delete",
                r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run",
                "/v",
                "EmailAIAgentReviewWeb",
                "/f",
            ],
            capture_output=True,
            text=True,
            encoding="gbk",
            errors="replace",
        )
        if result.returncode not in {0, 1}:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        command = (
            "$target='" + str(get_project_paths().root / "web_app.py").replace("'", "''") + "';"
            "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | "
            "Where-Object {$_.CommandLine -like ('*'+$target+'*')} | "
            "ForEach-Object {Stop-Process -Id $_.ProcessId -Force}"
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", command], capture_output=True)
        _safe_print("Web 审核后台已停止并取消登录自启")

    def run_forever(self):
        """同步启动常驻轮询，收到键盘中断时结束。"""
        try:
            asyncio.run(self.run_forever_async())
        except KeyboardInterrupt:
            _safe_print("已停止")

    async def run_forever_async(self):
        """连续执行收件和任务处理，每轮结束后按配置间隔等待。"""
        interval = self.config["mail"]["poll_interval"]
        _safe_print(f"邮件 Agent 已启动，模式: {self.mode}，间隔: {interval} 秒")
        # 上一轮处理结束后再计时，避免同一进程的两个轮询批次重叠执行。
        while True:
            await self.run_once_async()
            await asyncio.sleep(interval)

    def test_connection(self):
        """从命令行验证 IMAP 登录，不执行邮件收发。"""
        asyncio.run(self.test_connection_async())

    async def test_connection_async(self):
        """建立并释放 IMAP 连接，不触发 SMTP 测试投递。"""
        fetcher = self._fetcher()
        try:
            await fetcher.connect_async()
            _safe_print("IMAP 连接成功")
        finally:
            await fetcher.disconnect_async()
        _safe_print("SMTP 测试请使用显式发信测试，连接测试不再自动发送邮件")


def usage():
    """在命令行显示可用的收件、审核、监控和检索命令。"""
    _safe_print(
        "用法: python main.py [once|forever|monitor|monitor-status|test-alert|enable-mail-alerts|disable-mail-alerts|backup-db|repair-ticket-times [--all-statuses] [--apply]|quality-report [天数]|test|drafts|review ID|edit ID 正文文件|approve ID|reject ID [原因]|stats|rag-build|rag-search 查询|rag-health|rag-eval|rag-eval-support|install-task|remove-task|install-web-task|remove-web-task]"
    )
