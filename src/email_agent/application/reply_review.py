"""合并独立模型判断和本地规则，给每份草稿保存可追溯的复核结果。"""

import hashlib
import re
import unicodedata
from dataclasses import dataclass, replace

from email_agent.application.case_assistance import CaseAssistance, case_assistance
from email_agent.application.mail_retrieval import MailEvidence
from email_agent.domain.mail_routing import current_request_body, reply_risk_types
from email_agent.domain.product_apps import identify_app
from email_agent.domain.product_identifiers import product_models, version_mentions
from email_agent.domain.reply_checks import REPLY_CHECKS

# 只比较明确规格，不将普通步骤编号作为产品参数，也不推断单位换算。
_SPEC = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*[- ]?\s*"
    r"(watts?|w|volts?|v|amps?|a|ma|[kmg]bps|[kmg]bit/s|ports?|meters?|metres?|m|km|瓦|伏|米|个端口)"
    r"(?![a-z0-9])",
    re.ASCII,
)
# 同一物理单位的中英文常见拼写，保持数值与单位同时匹配。
_UNITS = {
    "watts": "w",
    "watt": "w",
    "瓦": "w",
    "volts": "v",
    "volt": "v",
    "伏": "v",
    "amps": "a",
    "amp": "a",
    "ports": "port",
    "个端口": "port",
    "meters": "m",
    "meter": "m",
    "metres": "m",
    "metre": "m",
    "米": "m",
}
# 保留链接路径的大小写；页面只报告有无依据，不回传被拦截的外部地址。
_URL = re.compile(r"https?://[^\s<>\"'，。]+", re.I)


def _facts(text: str) -> tuple[set, set, set, set]:
    """一次提取可精确比较的产品、版本、规格和链接，不做近似型号推断。"""
    normalized = unicodedata.normalize("NFKC", text).lower()
    specs = {(n, _UNITS.get(unit, unit)) for n, unit in _SPEC.findall(normalized)}
    urls = {url.rstrip(".,;:!?)]") for url in _URL.findall(text)}
    return product_models(normalized), version_mentions(normalized), specs, urls


def _version_conflict(claims: set, source: set) -> bool:
    """同编号不能跨硬件和固件借用，未指明版本类型的资料可按完整编号核对。"""
    for kind, number in claims:
        if not any(
            number == value and (kind == label or "unknown" in (kind, label))
            for label, value in source
        ):
            return True
    return False


def _fingerprint(body: str) -> str:
    """绑定被复核的正文，允许草稿文件和浏览器使用不同换行符。"""
    canonical = body.replace("\r\n", "\n").replace("\r", "\n").strip()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def matches_review(report: dict, body: str) -> bool:
    """核对当前展示的正文与复核对象，手工改过的内容不能继承原结论。"""
    return bool(body) and report.get("body_hash") == _fingerprint(body)


def check_reply(ai, question: str, evidence: str, reply: str, *, model_enabled: bool) -> dict:
    """要求模型逐项返回布尔值，本地命中的问题不能被模型覆盖，异常时保留人工审核。"""
    products, versions, specs, urls = _facts(reply)
    known_products, known_versions, known_specs, known_urls = _facts(evidence)
    requested_products, requested_versions, _, _ = _facts(question)
    issues = set(reply_risk_types(reply))
    # 本地单独核对应用，不接受模型对错误应用名的放行。安全澄清稿仍需人工确认。
    app = identify_app(question)
    if app.requires_clarification(reply) or reply.strip().startswith(app.clarification()):
        issues.add("application")
    if products - (requested_products or known_products) or (
        known_products and products - known_products
    ):
        issues.add("product")
    if _version_conflict(versions, requested_versions or known_versions) or (
        known_versions and _version_conflict(versions, known_versions)
    ):
        issues.add("version")
    if specs - known_specs:
        issues.add("parameters")
    if urls - known_urls:
        issues.add("grounding")

    model = "disabled"
    if model_enabled:
        try:
            # 缺失或截断上下文时不允许通过。历史好评和其他客户的材料不进入此请求。
            if (
                not evidence.strip()
                or len(question) + len(evidence) + len(reply) > 48000
                or len(question.partition("\n")[2]) > 3000
            ):
                raise ValueError("复核依据不完整或超长")
            verdict = ai.review_reply(question, evidence, reply)
            if (
                not isinstance(verdict, dict)
                or verdict.keys() != REPLY_CHECKS.keys()
                or any(type(value) is not bool for value in verdict.values())
            ):
                raise ValueError("复核结果格式无效")
            issues.update(key for key, passed in verdict.items() if not passed)
            model = "completed"
        except Exception:
            # 不存储模型错误原文，也不触发整封邮件重试或第二次起草。
            model = "unavailable"
    status = {"disabled": "rules_only", "completed": "passed", "unavailable": "unavailable"}[model]
    return {
        "status": "flagged" if issues else status,  # 复核摘要，规则通过与模型通过分开显示
        "model": model,  # 单独保留模型状态，规则已拦截时仍可知道模型是否可用
        "issues": [
            key for key in (*REPLY_CHECKS, "application") if key in issues
        ],  # 仅保存预定义问题代码
        "body_hash": _fingerprint(reply),  # 防止编辑后沿用旧结论
    }


@dataclass(frozen=True)
class DraftReview:
    """为同步收件、异步收件和人工起草统一准备辅助提示以及审核依据。"""

    question: str  # 仅本轮来信的主题和正文
    evidence: MailEvidence  # 实际用于起草的资料与检索记录，外搜时使用对应来源
    assistance: CaseAssistance  # 固定提示供起草使用，原案例引用仅在本地展示
    model_enabled: bool  # 是否通过现有模型额外请求一次独立复核

    @classmethod
    def prepare(cls, agent, email, intent, evidence: MailEvidence, *, external=False):
        """只给具备本地依据且型号无冲突的技术问题匹配历史案例。"""
        workflow = agent.config.get("workflow", {})
        assistance = CaseAssistance()
        if (
            workflow.get("case_assistance_enabled") is True
            and not external
            and evidence.hit_count
            and not evidence.product_conflicts
            and intent.sentiment in ("neutral", "positive", "negative")
            and intent.urgency in ("low", "medium")
        ):
            assistance = case_assistance(agent.db, email, intent.intent)
        return cls(
            f"{email.subject}\n{current_request_body(email.body_text)}",
            evidence,
            assistance,
            workflow.get("reply_review_enabled") is True,
        )

    def with_hints(self, history: str) -> str:
        """将通用核对提示与本次会话分段，避免混入知识依据或历史客户原文。"""
        if not self.assistance.context:
            return history
        return f"{history}\n\n## 独立排查提示（非客户对话）\n{self.assistance.context}"

    def verify(self, ai, reply: str) -> tuple[MailEvidence, list[str]]:
        """返回更新过的证据快照和阻断原因，由调用方按各自的任务版本保存。"""
        # 本地检索已将产品摘要并入知识正文。外部通用资料需要单独拼接本机产品资料。
        sources = self.evidence.knowledge
        if self.evidence.product_context and self.evidence.product_context not in sources:
            sources += "\n" + self.evidence.product_context
        report = check_reply(ai, self.question, sources, reply, model_enabled=self.model_enabled)
        trace = {**self.evidence.trace, "reply_review": report}
        blocks = []
        if report["issues"]:
            blocks.append("reply_review_flagged")
        if report["model"] == "unavailable":
            blocks.append("reply_review_unavailable")
        if self.assistance.references or self.assistance.degraded:
            trace["case_assistance"] = {
                "references": self.assistance.references,  # 审核员可回看原案例
                "degraded": self.assistance.degraded,  # 检索异常时跳过提示，仍保留知识依据
            }
        if self.assistance.context:
            blocks.append("case_assisted")
        return replace(self.evidence, trace=trace), blocks
