"""将邮件及其附件转换成检索条件，统一处理同步和异步入口的知识筛选。"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from email_agent.domain.mail_routing import requires_manual_review
from email_agent.domain.models import MultimodalObservation, ParsedEmail, RetrievalQuery
from email_agent.domain.product_apps import SWITCH_APP, identify_app, matches_app_source
from email_agent.domain.registration_delivery import concerns_registration_delivery
from email_agent.domain.repositories import KnowledgeContextFormatter, KnowledgeRetriever
from email_agent.domain.web_query import public_search_text
from email_agent.infrastructure.attachment_storage import StoredAttachment
from email_agent.infrastructure.product_index import (
    ProductIndex,
    ProductRecord,
    detect_product_conflicts,
    format_product_context,
)

# 外搜词已经过脱敏。仅归并同一类故障的常用中英文说法，保留 VLAN 等专用术语。
_TOPICS = (
    "offline disconnect disconnected disconnection disconnecting connect connected connection connectivity connecting link cable ethernet 离线 掉线 断网 断连 无法连接 连接失败 不通 断开 连接 网线 以太网",
    "power voltage budget watts watt 供电 电压 功率",
    "speed bandwidth 速率 带宽",
    "ports port 网口 端口",
    "fiber fibre 光口 光模块",
    "binding 绑定 添加设备",
    "login 登录",
    "configuration setup 配置 安装 设置",
    "firmware 固件版本 版本号",
    "indicator led blinking 指示灯 闪烁 不亮 亮灯",
)
# 同组中英文词统一映射到首词，用于比较公开搜索结果的主题。
_TOPIC_MAP = {word: group.split()[0] for group in _TOPICS for word in group.split()}
# 外搜主题比对时排除的通用词，防止仅凭设备大类判定相关。
_GENERIC = set(
    "switch switches network troubleshooting error failed failure 交换机 网络 故障".split()
)
# 从公开词中识别疑似设备型号，另行检查型号是否一致。
_MODEL = re.compile(r"[a-z][a-z-]*\d{2,4}[a-z]{0,2}")


def _web_topics(public_terms: str) -> tuple[set[str], set[str]]:
    """分离公开检索词中的型号和故障主题，排除 RJ45 等通用接口词。"""
    words = set(public_terms.lower().split())
    models = {term for term in words if term != "rj45" and _MODEL.fullmatch(term)}
    topics = {_TOPIC_MAP.get(term, term) for term in words - models - _GENERIC}
    return models, topics


@dataclass(frozen=True)
class MailEvidence:
    """本地检索结果。外部查询留给调用方根据风险和命中数决定是否使用。"""

    # 供生成回复参考的知识片段、产品资料或型号冲突时的澄清提示。
    knowledge: str
    # 通过分数筛选的本地知识片段数，不含产品资料。
    hit_count: int
    # 本次检索采用的本地片段最低分。
    min_confidence: float
    # 命中产品的规格摘要，未找到产品时为空。
    product_context: str
    # 产品资料与来信、图片等证据之间的冲突，供发信前复核。
    product_conflicts: list[str]
    # 仅供外部搜索的公开检索条件，不需要外搜时查询文本为空。
    web_query: RetrievalQuery
    # 本地检索方式、候选命中或跳过原因，供工作台追溯。
    trace: dict


@dataclass(frozen=True)
class MailRetrieval:
    """综合原文、译文、媒体与附件生成本地检索依据及可用的外搜词。"""

    # 按结构化条件返回本地知识候选片段。
    retriever: KnowledgeRetriever
    # 从邮件和附件文本提取型号等标识的函数。
    extract_identifiers: Callable[[str], list[str]]
    # 可选产品索引，用于统一型号及核对规格。
    product_index: ProductIndex | None
    # 置信度筛选前最多召回的知识片段数。
    top_k: int
    # 片段分数达到该值才计入本地命中。
    min_confidence: float

    @staticmethod
    def external_relevance(search_query: str, title: str, snippet: str) -> float:
        """仅用公开技术词估算主题覆盖率。分值不代表资料真实或适用的概率。"""
        if requires_manual_review(f"{title}\n{snippet}"):
            return 0.0
        requested, topics = _web_topics(search_query)
        models, found = _web_topics(public_search_text(title, snippet))
        if requested and models and not requested.intersection(models):
            return 0.0
        if topics:
            return len(topics.intersection(found)) / len(topics)
        return float(bool(requested.intersection(models)))

    def _models_disagree(
        self, email: ParsedEmail, observation: MultimodalObservation | None
    ) -> bool:
        """判断来信与图片中可识别的标准型号是否完全没有交集。"""
        if not self.product_index or not observation:
            return False
        # 只比较客户原文与图片中的产品型号。译文、普通附件和设备序列号不能覆盖任一方。
        image_ids = [
            *(getattr(observation, "model_numbers", None) or []),
            *(getattr(observation, "product_identifiers", None) or []),
        ]
        if not image_ids:
            return False
        # find 返回同一索引中的标准型号，GS-105 和 GS105 因此视为同一产品。
        pictured = {record.model for record in self.product_index.find(image_ids)}
        if not pictured:
            return False
        text_ids = self.extract_identifiers(f"{email.subject}\n{email.body_text}")
        written = {record.model for record in self.product_index.find(text_ids)}
        return bool(written) and written.isdisjoint(pictured)

    def retrieve(
        self,
        email: ParsedEmail,
        intent: str,
        translated: dict,
        observation: MultimodalObservation | None,
        attachments: list[StoredAttachment],
        attachment_context: str,
    ) -> MailEvidence:
        """先核对型号，再检索本地资料并准备外搜条件，此处不发起联网请求。"""
        if self._models_disagree(email, observation):
            # 两套产品资料都不能作为回复依据。仅提供澄清指引，沿用冲突草稿的人工审核流程。
            return MailEvidence(
                knowledge=(
                    "The email and the device label identify different models. "
                    "Only ask the customer to confirm the exact model and hardware revision. "
                    "Withhold specifications, setup instructions and firmware recommendations."
                ),
                hit_count=0,
                min_confidence=self.min_confidence,
                product_context="",
                product_conflicts=["product_conflict"],
                web_query=RetrievalQuery(text="", intent=intent),
                trace={
                    "mode": "product_conflict",
                    "query": "",
                    "hits": [],
                    "degraded_reason": "邮件与图片中的型号不一致，已跳过检索，请核对设备型号和硬件版本。",
                },
            )
        # 译文有时会遗漏 IOT。产品线只能由本次原文决定，保留客户实际打开的应用。
        app = identify_app(f"{email.subject}\n{email.body_text}")
        # 注册验证邮件的问题只能参考同一主题，不能以摄像头配网、登录或产品规格替代。
        registration = bool(app.mentioned) and concerns_registration_delivery(
            f"{email.subject}\n{email.body_text}"
        )
        target = app.target if app.relevant else ""
        # 应用类问题仅按原文、设备标签和附件提取型号，避免错误译文引入另一产品的参数。
        base_text = f"{email.subject}\n{email.body_text}"
        if not app.relevant:
            base_text += f"\n{translated['subject']}\n{translated['body']}\n{' '.join(translated['keywords'])}"
        visual_ids = _visual_ids(observation)
        local_ids = list(
            dict.fromkeys(
                self.extract_identifiers(f"{base_text}\n{attachment_context}") + visual_ids
            )
        )
        records = self.product_index.find(local_ids) if self.product_index else []
        matched = [
            record
            for record in records
            if matches_app_source(
                target, record.source, record.section, f"{record.model} {record.family}"
            )
        ]
        mismatched = len(matched) != len(records)
        records = matched
        product_context = "" if registration else format_product_context(records)
        # 图片识别与产品资料冲突时，保留检索依据并将冲突交给自动发送规则处理。
        conflicts = detect_product_conflicts(records, observation)
        if app.needs_confirmation or mismatched:
            conflicts.append("app_confirmation")
        terms = app.keywords(translated["keywords"]) if app.relevant else translated["keywords"]
        if target == SWITCH_APP:
            terms = [*terms, "云网管交换机"]
        keywords = tuple(
            terms
            + _visual_terms(observation)
            + _attachment_terms(attachments)
            + _product_terms(records)
        )
        summary = observation.summary if observation else ""
        local_query = RetrievalQuery(
            text="\n".join(filter(None, (translated["body"], attachment_context, product_context))),
            subject=translated["subject"],
            summary="\n".join(filter(None, (summary, attachment_context, product_context))),
            intent=intent,
            keywords=keywords,
            identifiers=tuple(local_ids),
            product_app=target,
        )
        results = self.retriever.retrieve(local_query, self.top_k)
        # 先按 top_k 召回候选，再按置信度筛选。后续是否联网只看通过筛选的片段数。
        hits = [
            hit
            for hit in results
            if hit.score >= self.min_confidence
            and matches_app_source(target, hit.source, hit.section, hit.content)
            and (
                not registration or concerns_registration_delivery(f"{hit.section}\n{hit.content}")
            )
        ]
        # 仅名称归属或用错应用时可以依靠公司规则澄清，不把它当作另一个技术命中。
        app_guidance = ""
        if not registration and (app.asks_choice or (app.mentioned and app.needs_confirmation)):
            app_guidance = app.instruction()
            if not hits and "app_confirmation" not in conflicts:
                conflicts.append("app_confirmation")
        # 外搜仅从邮件、译文及图片型号提取公开词，排除附件、OCR 和产品库补充的字段。
        public_text = ""
        if (
            not hits
            and not app.relevant
            and not requires_manual_review(f"{translated['subject']}\n{translated['body']}")
        ):
            public_text = public_search_text(
                translated["subject"],
                translated["body"],
                email.subject,
                email.body_text,
                *(observation.model_numbers if observation else []),
            )
        web_query = RetrievalQuery(text=public_text, intent=intent)
        trace = getattr(
            self.retriever,
            "last_trace",
            {
                "mode": "lexical",
                "query": local_query.combined_text,
                "hits": [
                    {
                        "source": hit.source,
                        "section": hit.section,
                        "score": hit.score,
                        "chunk_id": hit.metadata.get("chunk_id"),
                    }
                    for hit in hits
                ],
            },
        )
        if app.relevant:
            # 过滤后的展示记录与送入模型的依据一致，保留原始片段编号和排序得分。
            accepted = {(hit.source, hit.section, hit.metadata.get("chunk_id")) for hit in hits}
            trace = {
                **trace,
                "hits": [
                    entry
                    for entry in trace.get("hits", [])
                    if (entry.get("source"), entry.get("section"), entry.get("chunk_id"))
                    in accepted
                ],
                "product_app": {
                    "target": app.target,  # 本轮目标设备对应的应用
                    "mentioned": list(app.mentioned),  # 客户原文涉及的应用
                    "needs_confirmation": "app_confirmation" in conflicts,  # 设备或应用仍需核对
                },
            }
            if registration:
                trace["registration_delivery"] = (
                    True  # 仅命中直接的注册验证码送达资料时才有技术依据
                )
        # 产品资料可以补充回复依据，但不计入知识库片段的命中数。
        return MailEvidence(
            knowledge="\n\n".join(
                filter(
                    None, (KnowledgeContextFormatter.format(hits), product_context, app_guidance)
                )
            ),
            hit_count=len(hits),
            min_confidence=self.min_confidence,
            product_context=product_context,
            product_conflicts=conflicts,
            web_query=web_query,
            trace=trace,
        )


def _visual_terms(observation: MultimodalObservation | None) -> list[str]:
    """合并图像识别出的文字、设备状态和管理类型同义词，供本地检索。"""
    if not observation:
        return []
    terms = []
    for field in (
        "product_identifiers",
        "model_numbers",
        "device_ids",
        "port_composition",
        "versions",
        "label_text",
        "fault_signals",
        "connection_state",
        "indicator_state",
        "visible_text",
    ):
        terms.extend(getattr(observation, field, []) or [])
    management_type = getattr(observation, "switch_management_type", "unknown")
    if management_type == "managed":
        terms.extend(["管理型交换机", "网管交换机", "managed switch"])
    elif management_type == "unmanaged":
        terms.extend(["非管理型交换机", "非网管交换机", "unmanaged switch"])
    if observation.summary:
        terms.append(observation.summary)
    return list(dict.fromkeys(str(term).strip() for term in terms if str(term).strip()))


def _visual_ids(observation: MultimodalObservation | None) -> list[str]:
    """从识别结果提取产品与设备标识，转成小写后去重。"""
    if not observation:
        return []
    identifiers = []
    for field in ("product_identifiers", "model_numbers", "device_ids"):
        identifiers.extend(getattr(observation, field, []) or [])
    return list(dict.fromkeys(str(value).lower() for value in identifiers if str(value).strip()))


def _attachment_terms(stored_attachments: list[StoredAttachment]) -> list[str]:
    """取附件文件名去掉最后一个扩展名，作为本地检索词。"""
    terms = []
    for item in stored_attachments:
        filename = Path(item.filename).stem.strip()
        if filename:
            terms.append(filename)
    return list(dict.fromkeys(terms))


def _product_terms(records: list[ProductRecord]) -> list[str]:
    """汇总产品型号、管理类型、供电、端口和版本等规格词。"""
    terms = []
    for record in records:
        terms.extend([record.model, record.family, record.management_type, record.poe])
        terms.extend(record.ports)
        terms.extend(record.versions)
    return list(dict.fromkeys(str(term).strip() for term in terms if str(term).strip()))
