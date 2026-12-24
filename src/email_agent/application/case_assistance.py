"""根据明确获好评的历史技术回复选择固定核对项，不向模型传递客户原文。"""

import re
import sqlite3
import unicodedata
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from email_agent.application.case_search import (
    _candidates,
    _Features,
    _threads,
    clean_case_text,
)
from email_agent.domain.mail_routing import current_request_body, requires_manual_review
from email_agent.domain.models import ParsedEmail
from email_agent.domain.product_apps import identify_app
from email_agent.domain.product_identifiers import VERSION_TOKEN, product_models, version_mentions
from email_agent.domain.support_types import TECHNICAL_TYPES, normalize_intent
from email_agent.infrastructure.mail_scope import register_mail_scope

# 每条规则依次给出适用主题、历史答案中应有的线索、允许传给模型的固定文字。
# 仅允许观察、核对类提示，绝不从历史答案截取参数、命令或设置值。
_CHECKS = (
    (
        {"PoE 供电", "供电异常", "供电预算"},
        r"供电预算|功率预算|功率不足|power budget|wattage",
        "核对供电预算与受电设备需求",
    ),
    ({"PoE 供电", "供电异常"}, r"供电标准|802\.3(?:af|at|bt)|poe standard", "核对供电标准是否匹配"),
    (
        {"PoE 供电", "供电异常", "丢包", "网络断连", "链路速率"},
        r"网线|线缆|\bcables?\b",
        "检查线缆连接情况",
    ),
    (
        {"PoE 供电", "供电异常", "网络断连", "指示灯"},
        r"指示灯|灯状态|\bleds?\b",
        "确认端口指示灯状态",
    ),
    ({"网络断连", "丢包", "链路速率"}, r"协商|双工|negotiation|duplex", "核对链路两端的协商状态"),
    ({"VLAN"}, r"\bpvid\b|tagged|untagged|端口成员|端口归属", "核对端口所属 VLAN 和标签方式"),
    ({"地址分配", "设备登录"}, r"\bdhcp\b|子网|网段|subnet|ip address", "核对地址获取方式及网段"),
    ({"光模块"}, r"波长|单模|多模|wavelength|(?:single|multi)[- ]?mode", "核对两端模块与光纤规格"),
    ({"环路保护"}, r"拓扑|topology|生成树|\b(?:r?stp|mstp)\b", "确认网络拓扑和环路保护状态"),
    ({"链路聚合"}, r"聚合模式|聚合组|成员端口|\blacp\b", "核对两端聚合模式和成员端口"),
    ({"端口镜像"}, r"源端口|目的端口|(?:source|destination) ports?", "核对镜像源端口和目的端口"),
)


@dataclass(frozen=True)
class CaseAssistance:
    """严格分开模型可见的固定提示与工作台内部的审计引用。"""

    context: str = ""  # 仅由预定义检查项拼接，不含历史邮件编号或历史原文。
    references: list[dict] = field(default_factory=list)  # 本地授权审核页面展示的命中依据。
    degraded: bool = False  # 案例库读取异常时为真，正常无匹配为假。


def _versions(text: str) -> dict[str, str] | None:
    """按类型核对完整版本号，同一类型存在多个值时拒绝使用该记录。"""
    versions = {}
    for kind, value in version_mentions(text):
        if versions.setdefault(kind, value) != value:
            return None
    return versions


def _normalize(text: str) -> str:
    """兼容全角字符及型号与版本间的短横线，如 GS108-V2。"""
    return re.sub(r"(?<=\d)[_-](?=[vV]\d)", " ", unicodedata.normalize("NFKC", text))


def _question(subject: str, body: str) -> _Features:
    """去除称呼、引用和签名，仅使用当前问题匹配技术标签。"""
    text = clean_case_text(subject) + " " + clean_case_text(current_request_body(body))
    # 固件版本已独立比对，避免中文“固件版本”比英文 F/W 多出一个故障主题。
    features = _Features.parse(VERSION_TOKEN.sub(" ", _normalize(text)))
    # PoE 也可能只是“PoE 交换机”的产品描述。缺少供电诉求时不引入供电排查项。
    if not features.topics & {"供电异常", "供电预算"}:
        features.topics.discard("PoE 供电")
    return features


def _select(rows, group, email, current, versions, app, limit):
    """先校验业务边界，再按技术相关性及结案时间排序，每个会话和模板只取一次。"""
    excluded = {group(email.message_id), group(email.in_reply_to)}
    matches = []
    for key, title, body, kind, origin, _, answer in rows:
        kind = normalize_intent(kind)
        thread = group(key)
        if thread in excluded or kind not in TECHNICAL_TYPES:
            continue
        if not all(isinstance(x, str) for x in (title, body, answer)):
            continue
        complete = _normalize(f"{title}\n{body}\n{answer}")
        if (
            product_models(complete) != current.models
            or _versions(complete) != versions
            or requires_manual_review(complete)
        ):
            continue
        case = _question(title, body)
        # 仅同型号、问题主题相同才借用排查思路，不能因为答复里提到某个术语而命中。
        if case.models != current.models or not current.topics.issubset(case.topics):
            continue
        solution = clean_case_text(answer)
        # 同一型号也可能被客户添加到错误的应用。只取本轮问题与已发送答复，避免旧引文的干扰。
        previous = identify_app(f"{title}\n{current_request_body(body)}\n{solution}")
        if previous.needs_confirmation or (
            (app.relevant or previous.relevant) and app.target != previous.target
        ):
            continue
        steps = [
            label
            for topics, clue, label in _CHECKS
            if topics & current.topics and re.search(clue, solution, re.IGNORECASE | re.ASCII)
        ][:3]
        if not steps:
            continue
        score, _ = current.match(case, explicit=True)
        reference = {
            "message_id": key,  # 仅供本地回溯，禁止放入模型提示。
            "source": origin,  # 已获人工好评的已投递记录。
            "intent": kind,  # 历史问题的规范化技术分类。
            "topics": sorted(current.topics & case.topics),  # 预定义的共同主题。
            "steps": steps,  # 本次采用的固定核对项。
            "score": score,  # 型号、主题与问题词项的相关性分数。
        }
        matches.append((thread, reference))
    references = []
    seen_steps = set()
    for thread, ref in sorted(matches, key=lambda pair: pair[1]["score"], reverse=True):
        if thread in excluded or set(ref["steps"]) <= seen_steps:
            continue
        excluded.add(thread)
        seen_steps.update(ref["steps"])
        references.append(ref)
        if len(references) >= limit:
            break
    return references


def case_assistance(db, email: ParsedEmail, intent: str, *, limit: int = 2) -> CaseAssistance:
    """在独立只读快照内检索，最多两例。调用方仍须校验本地知识依据并要求人工审核。"""
    if type(limit) is not int or limit <= 0 or normalize_intent(intent) not in TECHNICAL_TYPES:
        return CaseAssistance()
    try:
        text = _normalize(f"{email.subject}\n{email.body_text}")
        if email.excluded_from_support or requires_manual_review(text):
            return CaseAssistance()
        current = _question(email.subject, email.body_text)
        app = identify_app(text)  # 仅用本次来信判断目标应用，历史案例不能决定产品归属。
        versions = _versions(text)
        if (
            app.needs_confirmation
            or len(current.models) != 1
            or product_models(text) != current.models
            or not current.topics
            or versions is None
        ):
            return CaseAssistance()
        uri = Path(db.db_path).resolve(strict=True).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as conn:
            conn.execute("BEGIN")
            register_mail_scope(conn)
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            rows = list(_candidates(conn, tables, approved_only=True))
            if not rows:
                return CaseAssistance()
            group = _threads(conn, "outbound_deliveries" in tables)
        refs = _select(rows, group, email, current, versions, app, min(limit, 2))
    except (sqlite3.Error, OSError, TypeError, ValueError, AttributeError):
        # 兼容旧邮件库或暂时不可读的文件，不在诊断结果中包含路径、邮件和异常原文。
        return CaseAssistance(degraded=True)
    if not refs:
        return CaseAssistance()
    checks = dict.fromkeys(step for ref in refs for step in ref["steps"])
    context = (
        "历史案例仅提供核对方向，不能作为事实依据。只使用当前邮件和本地知识资料支持的内容，"
        "不得引用其他客户、推断故障原因或断言问题已解决。\n"
        + "\n".join(f"- {step}" for step in checks)
    )
    return CaseAssistance(context=context, references=refs)
