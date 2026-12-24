"""客服主动纠正分流并重新起草。只提供待审稿，不进入自动发送分支。"""

from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from sqlite3 import Row
from threading import Lock
from uuid import uuid4

import httpx

from email_agent.application.mail_retrieval import MailEvidence
from email_agent.application.reply_review import DraftReview
from email_agent.domain.mail_routing import current_request_body
from email_agent.domain.models import MultimodalObservation, ParsedEmail
from email_agent.domain.product_apps import identify_app
from email_agent.domain.registration_delivery import manual_delivery_inquiry
from email_agent.domain.support_types import TECHNICAL_TYPES
from email_agent.infrastructure.attachment_storage import (
    StoredAttachment,
    format_attachment_context,
)
from email_agent.infrastructure.llm import ModelOutputTruncated, TranslationFormatError
from email_agent.infrastructure.mail_job_store import MailJobStore
from email_agent.infrastructure.multimodal import format_multimodal_context
from email_agent.logger import get_logger

logger = get_logger("email_agent.manual_draft")  # 仅输出处理环节和异常类型，不包含来信和模型原文


class DraftNotSupported(Exception):
    """当前来信缺少明确技术分类或可供引用的本地依据，保留人工处理。"""


class DraftStageError(Exception):
    """只携带可直接展示的阶段说明，不向页面返回供应商的错误正文。"""


def _failure_reason(exc: Exception) -> tuple[str, str]:
    """将服务故障映射到稳定的诊断代码和客服可读提示。"""
    if isinstance(exc, ModelOutputTruncated):
        return "truncated", "输出重试后仍被截断"
    if isinstance(exc, TranslationFormatError):
        return "invalid_translation", "未返回有效译文"
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "timeout", "请求超时"
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        hint = {
            401: "认证失败，请检查模型密钥",
            403: "访问被拒绝，请检查模型权限",
            402: "额度不足，请检查模型账户",
            429: "请求频率受限，请稍后重试",
        }.get(status, "服务请求失败")
        return f"http_{status}", f"{hint}（HTTP {status}）"
    if isinstance(exc, httpx.RequestError):
        return "network", "连接失败，请检查模型服务和网络"
    return "failed", "失败，请查看工作台日志"


@contextmanager
def _stage(name: str):
    """按实际出错的环节记录脱敏诊断，业务分流和工单冲突仍由原路径处理。"""
    try:
        yield
    except DraftNotSupported:
        raise
    except Exception as exc:
        code, hint = _failure_reason(exc)
        logger.warning("人工起草：%s失败，原因=%s，类型=%s", name, code, type(exc).__name__)
        raise DraftStageError(f"{name}{hint}，原工单未改变") from None


def _translate(ai, email: ParsedEmail) -> tuple[dict, str, str]:
    """翻译截断、格式错误或超时时丢弃译文，仅为人工起草按本轮原文查询本地资料。"""
    try:
        return ai.translate_for_retrieval(email.subject, email.body_text), "", ""
    except (
        ModelOutputTruncated,
        TranslationFormatError,
        httpx.TimeoutException,
        TimeoutError,
    ) as exc:
        code, hint = _failure_reason(exc)
        logger.warning("人工起草：检索翻译%s，原因=%s，改用原文检索本地资料", hint, code)
        query = {"subject": email.subject[:500], "body": email.body_text[:3000], "keywords": []}
        return query, code, f"检索翻译{hint}，已改用来信原文检索本地资料"


def _registration_inquiry(email: ParsedEmail, evidence: MailEvidence) -> tuple[str, MailEvidence]:
    """人工重新起草的特例。只准备信息补充询问，保留零条技术命中和模板来源。"""
    if not evidence.trace.get("registration_delivery") or evidence.product_conflicts:
        return "", evidence
    text = f"{email.subject}\n{email.body_text}"
    inquiry = manual_delivery_inquiry(identify_app(text), text)
    if not inquiry:
        return "", evidence
    trace = dict(evidence.trace)
    trace["manual_template"] = "registration_delivery"  # 明确标记人工核查模板来源
    notice = "无注册邮件送达的直接资料，采用人工核查模板，仅询问请求时间，未查询或激活账号"
    trace["degraded_reason"] = "；".join(filter(None, (trace.get("degraded_reason"), notice)))
    policy = (
        "仅可询问注册邮件最后一次请求的日期、时间和时区。不能承诺送达或激活，不能索取密码或验证码。"
    )
    return inquiry, replace(evidence, trace=trace, knowledge=policy)


@dataclass(frozen=True)
class DraftRequest:
    """在工作台请求线程读取完成的起草快照，后台不共享工作台的业务查询连接。"""

    row: Row  # 原始来信与此前保存的附件、视觉分析记录
    email: ParsedEmail  # 去除旧引文后供本次模型分析的问题
    history: str  # 同一客户已核实的往来记录
    category: str  # 客服指定的技术类别，空串表示由模型重判
    version: str  # 发起时的工单和原件版本，写入时必须保持一致
    actor: str  # 当前已认证的操作账号


@dataclass(frozen=True)
class DraftOutcome:
    """后台任务的最小结果，不在进度缓存中保留来信、模型输入或异常对象。"""

    status: str  # 草稿就绪、依据不足、版本冲突或生成失败
    message: str = ""  # 可直接展示给审核人的处理说明


class ManualDraftService:
    """在原工单和收件地址均有效时，重新识别诉求、检索本地知识并生成审核稿。"""

    def __init__(self, agent, review):
        """复用工作台的模型、知识库及审核服务，不启动收件流程。"""
        self.agent = agent  # 当前邮箱已初始化的模型和检索器
        self.review = review  # 负责原件地址核验、草稿版本及文件保存
        self._lock = Lock()  # 串行检查进行中的任务及其归属
        # 工作台请求由单线程接收，模型请求单独执行，期间仍可查询进度和浏览工单。
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="manual-draft")
        # 按任务号保留最近 32 次起草的发起人和进度，正常审核状态以数据库为准。
        self._tasks: OrderedDict[str, tuple[str, Future[DraftOutcome]]] = OrderedDict()

    def version(self, message_id: str) -> str:
        """获取可操作工单版本。没有投递账本的只读工作台不开放起草。"""
        store = getattr(self.agent, "mail_jobs", None)
        return store.redraft_version(message_id) if isinstance(store, MailJobStore) else ""

    def submit(self, message_id: str, version: str, category: str, actor: str) -> str:
        """先核对地址和工单，再把模型调用交给单独线程，避免长时间阻塞工作台。"""
        with self._lock:
            if self._tasks and not next(reversed(self._tasks.values()))[1].done():
                raise ValueError("工作台正在生成草稿，请稍后再试")
            if not version or version != self.version(message_id):
                raise ValueError("工单已变化或不能重新起草，请刷新邮件")
            row = self.agent.db.get_email(message_id)
            if not row or row["status"] != "escalated":
                raise ValueError("邮件已退出人工处理流程")
            recipient = self.review.validate_address(message_id)
            if recipient.casefold() == self.agent.sender.account.casefold():
                raise ValueError("不能为当前邮箱自己的邮件起草回复")
            # 当前问题与原始存档分开，避免历史购买记录影响新的分类及型号判断。
            email = ParsedEmail(
                message_id=message_id,
                subject=row["subject"] or "",
                sender=recipient,
                sender_name="",
                body_text=current_request_body(row["original_body"] or ""),
                body_html="",
                received_at=row["received_at"] or "",
                in_reply_to=row["in_reply_to"] or "",
            )
            history = "\n".join(
                f"[{item['role']}]: {item['content'][:500]}"
                for item in self.agent.db.get_reply_history(email)
            )
            snapshot = DraftRequest(row, email, history, category, version, actor)
            task = uuid4().hex  # 仅用于轮询进度，不暴露原邮件编号
            self._tasks[task] = (actor, self._executor.submit(self._generate, snapshot))
            if len(self._tasks) > 32:
                self._tasks.popitem(last=False)
            return task

    def result(self, task: str, actor: str, *, wait: bool = False) -> DraftOutcome | None:
        """只允许原发起人查询。轮询未完成时返回空，非轮询调用可等待结果。"""
        with self._lock:
            record = self._tasks.get(task)
            if not record or record[0] != actor:
                raise LookupError("任务不存在或已过期，请刷新核对邮件状态")
            future = record[1]
        return future.result() if wait or future.done() else None

    def _generate(self, snapshot: DraftRequest) -> DraftOutcome:
        """在后台生成草稿。失败时仅返回安全提示，不保留外部服务的请求和异常内容。"""
        try:
            body, intent, detected, evidence = self._compose(snapshot)
        except DraftNotSupported as exc:
            return DraftOutcome("unsupported", str(exc))
        except DraftStageError as exc:
            return DraftOutcome("failed", str(exc))
        except Exception as exc:
            logger.error("人工起草：任务异常，类型=%s", type(exc).__name__)
            return DraftOutcome("failed", "起草任务异常，请查看工作台日志，原工单未改变")
        try:
            self.review.save_operator_draft(
                snapshot.row,
                body,
                version=snapshot.version,
                actor=snapshot.actor,
                intent=intent,
                detected=detected,
                evidence=evidence,
            )
        except ValueError as exc:
            return DraftOutcome("conflict", str(exc))
        except Exception as exc:
            logger.error("人工起草：草稿保存失败，类型=%s", type(exc).__name__)
            return DraftOutcome("failed", "草稿保存异常，请刷新核对工单状态")
        return DraftOutcome("draft_ready")

    def _compose(self, snapshot: DraftRequest):
        """按本次问题重新分析，复用已有附件和视觉线索，只接受本地知识或型号核对指引。"""
        agent, row, email = self.agent, snapshot.row, snapshot.email
        with _stage("意图识别"):
            detected = agent.ai.analyze_intent(email.subject, email.body_text)
        selected = snapshot.category or detected.intent  # 人工选择优先于模型建议
        if selected not in TECHNICAL_TYPES:
            raise DraftNotSupported("未识别到明确的技术问题，请人工核实分类及业务诉求")
        # 即使运行模式为全自动，人工起草永不解除复核标记。
        intent = replace(detected, intent=selected, needs_human=True)
        with _stage("检索翻译"):
            translated, fallback, notice = _translate(agent.ai, email)
        with _stage("附件解析"):
            visual = agent.db.parse_multimodal_trace(row)
            observation = MultimodalObservation(**visual) if visual else None
            attachments = [
                StoredAttachment(**item) for item in agent.db.parse_attachment_manifest(row)
            ]
            limit = int(agent.config.get("attachments", {}).get("max_extracted_chars", 12000))
            context = format_attachment_context(attachments, max(0, limit))
        with _stage("本地检索"):
            evidence = agent._retrieve_evidence(
                email, intent, translated, observation, attachments, context, save_trace=False
            )
        if fallback:
            trace = dict(evidence.trace)
            trace["translation_fallback"] = fallback  # 本次改用原文检索的原因，不保存异常信息
            trace["degraded_reason"] = "；".join(
                filter(None, (notice, trace.get("degraded_reason")))
            )
            evidence = replace(evidence, trace=trace)
        reply = ""
        if not evidence.knowledge.strip():
            if not attachments and not observation and detected.intent in TECHNICAL_TYPES:
                reply, evidence = _registration_inquiry(email, evidence)
            if not reply:
                prefix = notice + "，" if notice else ""
                raise DraftNotSupported(prefix + "没有找到足够的本地知识依据，已保留人工工单")
        with _stage("历史案例检索"):
            review = DraftReview.prepare(agent, email, intent, evidence)
        if not reply:
            with _stage("草稿生成"):
                reply = agent.ai.generate_reply(
                    email.subject,
                    email.body_text,
                    intent,
                    evidence.knowledge,
                    history=review.with_hints(snapshot.history),
                    multimodal_context="\n".join(
                        filter(
                            None, (format_multimodal_context(observation), evidence.product_context)
                        )
                    ),
                    attachment_context=context,
                )
        # 人工起草始终待审，证据与草稿在版本校验通过后一起保存。
        with _stage("草稿复核"):
            evidence, _ = review.verify(agent.ai, reply)
        return reply, intent, detected.intent, evidence
