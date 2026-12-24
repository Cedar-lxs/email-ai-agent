"""领域数据模型。"""

from dataclasses import dataclass, field
from typing import Any

from .mail_exclusion import exclusion_reason


@dataclass
class EmailMedia:
    """从邮件解析出的图片或视频，保留原始字节供后续校验和落盘。"""

    media_id: str  # 邮件内引用媒体的标识
    filename: str  # 原文件名，缺失时由解析器生成
    content_type: str  # 媒体的 MIME 类型
    source: str  # 区分附件、正文内嵌和 CID 引用
    content_id: str = ""  # HTML 中 cid 链接对应的 Content-ID
    size_bytes: int = 0  # 解码后的字节数
    data: bytes = b""  # 解码后的媒体内容
    metadata: dict[str, Any] = field(default_factory=dict)  # 解析器附带的扩展属性


@dataclass
class EmailAttachment:
    """随邮件接收的普通文件，供人工审核时查阅。"""

    attachment_id: str  # 定位附件的标识，下载时与邮件 ID 配合使用
    filename: str  # 供审核人员辨识的附件名
    content_type: str  # 邮件声明的 MIME 类型
    source: str  # 普通附件或内嵌文件
    size_bytes: int = 0  # 解码后的字节数
    data: bytes = b""  # 保存前的文件内容
    metadata: dict[str, Any] = field(default_factory=dict)  # 随附件保留的扩展属性


# 同一封邮件可能包含纯文本、HTML 和内嵌图片。解析时分开保存，供正文分析和媒体识别使用。
@dataclass
class ParsedEmail:
    """收件、意图识别和回复审核共用的来信记录。"""

    message_id: str  # 跨轮询去重和关联会话的标识，缺少 Message-ID 时由解析器生成
    subject: str  # 解码后的来信主题
    sender: str  # 从 From 解析出的邮箱地址
    sender_name: str  # From 中的显示名，仅供展示
    body_text: str  # 供意图识别和检索使用的纯文本
    body_html: str  # 保留的 HTML 正文，可包含内嵌资源引用
    received_at: str  # 收件时间，优先采用 IMAP 服务器内部时间
    in_reply_to: str = ""  # 原件指向的上封邮件 ID，用于关联会话
    imap_uid: str = ""  # 当前文件夹和 UIDVALIDITY 下的邮件编号
    media: list[EmailMedia] = field(default_factory=list)  # 可供多模态识别的图片和视频
    attachments: list[EmailAttachment] = field(default_factory=list)  # 供人工查阅的普通文件
    reply_to: str = ""  # 原件指定的回复地址，可能为空
    address_error: str = ""  # 地址冲突或解析失败的原因，有值时转人工核对
    bulk: bool = False  # 存在退订或群发邮件头，仅作为营销识别的辅助信号

    @property
    def excluded_from_support(self) -> bool:
        """按当前发件地址及正文判定是否跳过建单、检索和回复。"""
        return bool(exclusion_reason(self.sender, self.subject, self.body_text, bulk=self.bulk))


@dataclass(frozen=True)
class IngestionResult:
    """一次收件扫描的结果，区分已扫描、新建任务和待重试的邮件。"""

    discovered_job_ids: tuple[str, ...]  # 本轮新建的处理任务 ID
    scanned_uids: tuple[int, ...]  # 已完成扫描的 UID，可能包含重复邮件
    uid_validity: str  # 本轮 UID 所属的 IMAP 文件夹版本
    deferred_uids: tuple[int, ...] = ()  # 本次未完成、留待后续重试的 UID


@dataclass(frozen=True)
class StoredMedia:
    """已落盘的媒体文件或视频关键帧，后续识别通过路径读取。"""

    media_id: str  # 媒体清单与预览接口共用的标识
    filename: str  # 媒体文件名，供审核时展示
    content_type: str  # 读取和预览使用的 MIME 类型
    source: str  # 原件中的位置或视频抽帧来源
    path: str  # 实际落盘位置
    size_bytes: int  # 落盘文件的字节数
    content_id: str = ""  # 与原始邮件内嵌引用对应的 Content-ID
    derived_from: str = ""  # 视频帧所属的源视频 ID，原始文件留空
    metadata: dict[str, Any] = field(default_factory=dict)  # 媒体类别、帧位置等附加信息


@dataclass
class MultimodalObservation:
    """从图片和视频帧提取的线索，供产品识别、风险判断和追问使用。"""

    summary: str = ""  # 对画面内容和现象的简述
    visible_text: list[str] = field(default_factory=list)  # 画面中能辨认的文字
    product_identifiers: list[str] = field(default_factory=list)  # 可用于匹配产品资料的标识
    model_numbers: list[str] = field(default_factory=list)  # 识别到的产品型号候选
    device_ids: list[str] = field(default_factory=list)  # 具体设备的编号，可能含序列号
    port_composition: list[str] = field(default_factory=list)  # 各类接口的数量和组合
    versions: list[str] = field(default_factory=list)  # 画面中的硬件或软件版本
    switch_management_type: str = "unknown"  # 设备的管理方式，无法判断时为 unknown
    label_text: list[str] = field(default_factory=list)  # 从铭牌或标签读取的文字
    fault_signals: list[str] = field(default_factory=list)  # 掉线等可用于检索的故障现象
    connection_state: list[str] = field(default_factory=list)  # 接线及链路状态
    indicator_state: list[str] = field(default_factory=list)  # 指示灯的颜色、亮灭和闪烁情况
    risk_signals: list[str] = field(default_factory=list)  # 冒烟、进水等可能要求人工介入的风险
    needed_information: list[str] = field(default_factory=list)  # 仍需向客户确认的信息
    confidence: float = 0.0  # 识别结果的置信度，范围为 0 到 1
    raw_items: list[dict[str, Any]] = field(default_factory=list)  # 保留的识别明细，供复核提取结果
    errors: list[str] = field(default_factory=list)  # 识别期间遇到的问题，可能与部分结果并存
    diagnostics: dict[str, Any] = field(default_factory=dict)  # 输入图片、已提取字段等诊断信息


@dataclass
class IntentResult:
    """来信分类结果，供检索、回复生成与人工分流共用。"""

    intent: str  # 来信所属的业务或技术类别
    sentiment: str  # 来信表达的情绪，供回复措辞和人工审核参考
    urgency: str  # 问题的紧急程度
    summary: str  # 提炼后的客户诉求
    keywords: list[str]  # 补充知识检索的关键词
    needs_human: bool  # 模型建议转人工，最终由业务规则决定
    source_language: str = "unknown"  # 识别出的来信语言，无法判断时为 unknown
    product_app: str = ""  # 本轮设备对应的海外应用，独立于原有的业务意图和风险字段


@dataclass(frozen=True)
class RetrievalQuery:
    """将客户描述与产品标识分开传给检索器，兼顾语义和精确匹配。"""

    text: str  # 描述问题的主查询文本
    subject: str = ""  # 邮件标题提供的上下文
    summary: str = ""  # 从来信提炼的诉求
    intent: str = ""  # 辅助检索的意图类别
    keywords: tuple[str, ...] = ()  # 参与文本匹配的补充词
    identifiers: tuple[str, ...] = ()  # 单独进行精确匹配的型号或产品标识
    product_app: str = ""  # 应用类来信选择知识时限定产品线，其他查询留空

    @property
    def combined_text(self) -> str:
        """按主题、摘要、关键词和正文的顺序拼接非空查询内容。"""
        # 型号等标识单独用于精确匹配。此处拼接的文本用于关键词和语义检索。
        parts = [self.subject, self.summary, " ".join(self.keywords), self.text]
        return "\n".join(part.strip() for part in parts if part and part.strip())


@dataclass(frozen=True)
class KnowledgeChunk:
    """可单独索引和引用的一段知识，保留来源以便核对。"""

    chunk_id: str  # 由来源、章节和内容共同确定的片段标识
    content: str  # 用于检索及生成回复的正文
    source: str  # 证据所在的知识来源
    section: str  # 片段在来源中的章节位置
    content_hash: str  # 归一化正文的摘要值，供内容去重
    identifiers: tuple[str, ...] = ()  # 可用于精确命中的产品标识
    metadata: dict[str, Any] = field(default_factory=dict)  # 随知识片段传递的扩展属性


@dataclass(frozen=True)
class RetrievalTrace:
    """记录一次查询实际使用的检索方式及命中证据，供审核时回溯。"""

    mode: str  # 实际检索模式，如混合检索或 BM25
    query: str  # 本次使用的查询文本
    hits: tuple[dict[str, Any], ...]  # 按返回顺序保存的命中明细
    degraded_reason: str = ""  # 退回其他检索方式的原因，正常时为空


@dataclass(frozen=True)
class KnowledgeHit:
    """检索器返回的单条候选证据及其排序依据。"""

    content: str  # 可引用的知识正文
    source: str  # 用于追溯资料的来源
    section: str  # 证据对应的章节
    score: float  # 当前检索方式下的相关性分值
    metadata: dict[str, Any] = field(default_factory=dict)  # 型号、命中途径等证据信息


@dataclass(frozen=True)
class IndexStats:
    """索引构建结果，可同时包含可用条目和部分文件的加载错误。"""

    entries: int  # 已索引的知识条目数
    sources: int  # 知识来源数量
    errors: tuple[str, ...] = ()  # 加载失败或解析异常的说明
