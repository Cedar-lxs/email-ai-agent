"""领域数据模型。"""

from dataclasses import dataclass, field
from typing import Any


@dataclass
class EmailMedia:
    media_id: str
    filename: str
    content_type: str
    source: str
    content_id: str = ""
    size_bytes: int = 0
    data: bytes = b""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class EmailAttachment:
    attachment_id: str
    filename: str
    content_type: str
    source: str
    size_bytes: int = 0
    data: bytes = b""
    metadata: dict[str, Any] = field(default_factory=dict)


# 同一封邮件可能包含纯文本、HTML 和内嵌图片。解析时分开保存，供正文分析和媒体识别使用。
@dataclass
class ParsedEmail:
    message_id: str
    subject: str
    sender: str
    sender_name: str
    body_text: str
    body_html: str
    received_at: str
    in_reply_to: str = ""
    # message_id 用于关联业务记录和回复线程。imap_uid 用于在当前邮箱文件夹中定位原件。
    imap_uid: str = ""
    media: list[EmailMedia] = field(default_factory=list)
    attachments: list[EmailAttachment] = field(default_factory=list)
    # Reply-To 单独保留供核对。地址有歧义时仍需建档，但禁止直接投递。
    reply_to: str = ""
    address_error: str = ""


@dataclass(frozen=True)
class IngestionResult:
    # 重复扫描的 UID 也会计入 scanned_uids，只有新建任务才会出现在 discovered_job_ids。
    discovered_job_ids: tuple[str, ...]
    scanned_uids: tuple[int, ...]
    uid_validity: str
    deferred_uids: tuple[int, ...] = ()


@dataclass(frozen=True)
class StoredMedia:
    media_id: str
    filename: str
    content_type: str
    source: str
    path: str
    size_bytes: int
    content_id: str = ""
    # 视频关键帧通过这个字段关联源视频的 media_id，便于审核时追溯。
    derived_from: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class MultimodalObservation:
    summary: str = ""
    visible_text: list[str] = field(default_factory=list)
    product_identifiers: list[str] = field(default_factory=list)
    model_numbers: list[str] = field(default_factory=list)
    device_ids: list[str] = field(default_factory=list)
    port_composition: list[str] = field(default_factory=list)
    versions: list[str] = field(default_factory=list)
    switch_management_type: str = "unknown"
    label_text: list[str] = field(default_factory=list)
    fault_signals: list[str] = field(default_factory=list)
    connection_state: list[str] = field(default_factory=list)
    indicator_state: list[str] = field(default_factory=list)
    # 故障现象用于检索，冒烟、进水等风险信号还会影响是否转交人工。
    risk_signals: list[str] = field(default_factory=list)
    needed_information: list[str] = field(default_factory=list)
    confidence: float = 0.0
    raw_items: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    diagnostics: dict[str, Any] = field(default_factory=dict)


@dataclass
class IntentResult:
    intent: str
    sentiment: str
    urgency: str
    summary: str
    keywords: list[str]
    # 这是模型给出的建议，最终是否转人工还取决于业务类型、紧急程度和风险规则。
    needs_human: bool
    source_language: str = "unknown"


@dataclass(frozen=True)
class RetrievalQuery:
    text: str
    subject: str = ""
    summary: str = ""
    intent: str = ""
    keywords: tuple[str, ...] = ()
    identifiers: tuple[str, ...] = ()

    @property
    def combined_text(self) -> str:
        # 型号等标识单独用于精确匹配。此处拼接的文本用于关键词和语义检索。
        parts = [self.subject, self.summary, " ".join(self.keywords), self.text]
        return "\n".join(part.strip() for part in parts if part and part.strip())


@dataclass(frozen=True)
class KnowledgeChunk:
    chunk_id: str
    content: str
    source: str
    section: str
    # 归一化后的正文哈希用于去重，生成 chunk_id 时还会纳入来源和章节。
    content_hash: str
    identifiers: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RetrievalTrace:
    mode: str
    query: str
    hits: tuple[dict[str, Any], ...]
    # 例如向量服务不可用时，关键词检索仍可能有结果，这里保留降级原因。
    degraded_reason: str = ""


@dataclass(frozen=True)
class KnowledgeHit:
    content: str
    source: str
    section: str
    score: float
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IndexStats:
    entries: int
    sources: int
    errors: tuple[str, ...] = ()
