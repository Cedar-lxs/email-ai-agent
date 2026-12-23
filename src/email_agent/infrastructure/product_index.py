"""从本地知识库提取得到的结构化产品信息。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from email_agent.domain.models import MultimodalObservation


@dataclass
class ProductRecord:
    """本地资料中的产品属性，用于核对客户提供的型号和图片线索。"""

    model: str  # 资料中保留的原始产品型号
    family: str = ""  # 所属产品系列或分类
    management_type: str = "unknown"  # 网管能力，资料缺失时为 unknown
    ports: list[str] = field(default_factory=list)  # 端口类型、数量及组合说明
    poe: str = ""  # 资料注明的 PoE 能力、标准或端口信息
    versions: list[str] = field(default_factory=list)  # 适用版本列表
    source: str = ""  # 相对于知识库根目录的文件路径
    section: str = ""  # 定位具体资料的章节或目录


class ProductIndex:
    """以规范化型号为键合并产品资料，供邮件处理时精确查找。"""

    def __init__(self, records: list[ProductRecord] | None = None):
        """合并已有产品记录，同一规范型号只保留一份汇总结果。"""
        self._records: dict[str, ProductRecord] = {}  # 按规范化型号保存的合并记录
        for record in records or []:
            self._merge(record)

    @classmethod
    def from_knowledge(cls, knowledge_dir: Path) -> "ProductIndex":
        """先读取结构化产品文件，再用 Markdown 资料补充字段。"""
        index = cls()
        if not knowledge_dir.exists():
            return index
        for path in knowledge_dir.rglob("products.vector.json"):
            index._load_structured(path, knowledge_dir)
        for path in knowledge_dir.rglob("*.md"):
            index._load_markdown(path, knowledge_dir)
        return index

    def find(self, identifiers: list[str]) -> list[ProductRecord]:
        """按输入顺序返回精确匹配的产品，同一型号只返回一次。"""
        found: list[ProductRecord] = []
        seen: set[str] = set()
        for identifier in identifiers:
            key = _model_key(identifier)
            if key and key in self._records and key not in seen:
                found.append(self._records[key])
                seen.add(key)
        return found

    def _load_structured(self, path: Path, root: Path) -> None:
        """从产品文档的元数据和问答字段提取参数，忽略无法确定型号的记录。"""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        documents = data.get("documents", data) if isinstance(data, dict) else data
        if not isinstance(documents, list):
            return
        for document in documents:
            if not isinstance(document, dict):
                continue
            metadata = document.get("metadata") or {}
            answer = _key_values(str(document.get("answer", "")))
            model = _first_value(metadata, answer, "model", "型号", "product_model")
            if not model:
                model = _model_from_text(str(document.get("question", "")))
            if not model:
                continue
            ports = _values(metadata, answer, "ports", "port_composition", "端口", "端口组成")
            poe_ports = _first_value(metadata, answer, "poe_ports")
            if poe_ports:
                ports.append(f"{poe_ports} PoE ports")
            self._merge(
                ProductRecord(
                    model=model,
                    family=_first_value(metadata, answer, "family", "series", "category", "分类"),
                    management_type=_management_type(
                        _first_value(
                            metadata, answer, "management_type", "management", "managed", "管理"
                        )
                    ),
                    ports=ports,
                    poe=_first_value(metadata, answer, "poe", "poe_standard", "poe_ports"),
                    versions=_values(metadata, answer, "versions", "version", "版本"),
                    source=str(path.relative_to(root)),
                    section=str(document.get("section", "")),
                )
            )

    def _load_markdown(self, path: Path, root: Path) -> None:
        """从文档头、标题和正文提取型号及端口等规格。"""
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return
        front_matter = _key_values(_front_matter(text))
        heading_model = _model_from_text(text)
        model = _first_value(front_matter, {}, "model", "型号", "product_model") or heading_model
        if not model:
            return
        body_fields = _key_values(text)
        port_lines = re.findall(r"(?im)^\s*[-*]\s*\*{0,2}[^\n]*?(?:端口|ports?)[^\n]*$", text)
        ports = _values(front_matter, body_fields, "ports", "port_composition", "端口", "端口组成")
        ports.extend(_clean_markdown(line) for line in port_lines)
        self._merge(
            ProductRecord(
                model=model,
                family=_first_value(
                    front_matter, body_fields, "family", "series", "category", "分类"
                ),
                management_type=_management_type(
                    _first_value(
                        front_matter,
                        body_fields,
                        "management_type",
                        "management",
                        "managed",
                        "管理",
                    )
                    or text
                ),
                ports=ports,
                poe=_first_value(front_matter, body_fields, "poe", "poe_standard", "poe_ports"),
                versions=_values(front_matter, body_fields, "versions", "version", "版本"),
                source=str(path.relative_to(root)),
                section=str(path.relative_to(root).parent),
            )
        )

    def _merge(self, incoming: ProductRecord) -> None:
        """合并同型号属性，已有单值优先，端口和版本按出现顺序去重。"""
        key = _model_key(incoming.model)
        if not key:
            return
        existing = self._records.get(key)
        if not existing:
            self._records[key] = ProductRecord(
                model=incoming.model.strip(),
                family=incoming.family,
                management_type=incoming.management_type,
                ports=_unique(incoming.ports),
                poe=incoming.poe,
                versions=_unique(incoming.versions),
                source=incoming.source,
                section=incoming.section,
            )
            return
        # 合并同型号资料时优先沿用已有的单值属性，端口和版本则汇总去重。
        existing.family = existing.family or incoming.family
        if existing.management_type == "unknown":
            existing.management_type = incoming.management_type
        existing.ports = _unique(existing.ports + incoming.ports)
        existing.poe = existing.poe or incoming.poe
        existing.versions = _unique(existing.versions + incoming.versions)
        existing.source = _join_values(existing.source, incoming.source)
        existing.section = _join_values(existing.section, incoming.section)


def format_product_context(records: list[ProductRecord]) -> str:
    """将可核实的产品参数和来源整理为回复模型可读的资料。"""
    if not records:
        return ""
    lines = ["[Structured product facts]"]
    for record in records:
        facts = [f"model: {record.model}"]
        if record.family:
            facts.append(f"family: {record.family}")
        if record.management_type != "unknown":
            facts.append(f"management: {record.management_type}")
        if record.ports:
            facts.append(f"ports: {', '.join(record.ports)}")
        if record.poe:
            facts.append(f"PoE: {record.poe}")
        if record.versions:
            facts.append(f"versions: {', '.join(record.versions)}")
        if record.source:
            facts.append(f"source: {record.source}")
        lines.append("; ".join(facts))
    return "\n".join(lines)


def detect_product_conflicts(
    records: list[ProductRecord], observation: MultimodalObservation | None
) -> list[str]:
    """比较照片和本地资料中的管理类型，确认不一致时返回冲突标记。"""
    observed = _management_type(getattr(observation, "switch_management_type", "unknown"))
    if observed == "unknown":
        return []
    observed_models = {
        _model_key(value)
        for value in (
            getattr(observation, "product_identifiers", [])
            + getattr(observation, "model_numbers", [])
        )
        if _model_key(value)
    }
    # 图片中能识别出型号时只核对对应产品，避免其他候选型号造成误报。
    for record in records:
        if (not observed_models or _model_key(record.model) in observed_models) and (
            record.management_type in {"managed", "unmanaged"}
            and record.management_type != observed
        ):
            return ["product_conflict"]
    return []


def _key_values(text: str) -> dict[str, str]:
    """解析逐行的中英文冒号键值对，用小写字段名兼容不同文档。"""
    fields: dict[str, str] = {}
    for line in text.splitlines():
        match = re.match(
            r"^\s*(?:[-*]\s*)?\*{0,2}([^:\uff1a*]+?)\*{0,2}\s*[:\uff1a]\s*(.+?)\s*$", line
        )
        if match:
            fields[match.group(1).strip().lower()] = _clean_markdown(match.group(2))
    return fields


def _front_matter(text: str) -> str:
    """读取 Markdown 文件开头由三条短横线界定的元数据区。"""
    match = re.match(r"^---\s*\n(.*?)\n---", text, flags=re.DOTALL)
    return match.group(1) if match else ""


def _first_value(first: dict, second: dict, *names: str) -> str:
    """按字段别名顺序取首个非空值，同名时优先使用第一组数据。"""
    for name in names:
        for fields in (first, second):
            value = fields.get(name.lower()) if isinstance(fields, dict) else None
            if value not in (None, ""):
                return str(value).strip()
    return ""


def _values(first: dict, second: dict, *names: str) -> list[str]:
    """将选中的多值字段按逗号、分号或斜线拆分并剔除空项。"""
    value = _first_value(first, second, *names)
    if not value:
        return []
    return [item.strip() for item in re.split(r"[,;/]", value) if item.strip()]


def _management_type(value: object) -> str:
    """将管理能力归为网管型、非网管型或未知，先判断否定表述。"""
    normalized = str(value).strip().lower()
    if normalized in {"false", "unmanaged"} or "非管理" in normalized or "非网管" in normalized:
        return "unmanaged"
    if normalized in {"true", "managed"} or any(
        term in normalized for term in ("云管理", "网管", "管理型")
    ):
        return "managed"
    return "unknown"


def _model_from_text(text: str) -> str:
    """优先读取一级标题中的型号，否则查找产品参数或产品型号字段。"""
    match = re.search(r"(?m)^\s*#\s*([A-Za-z][A-Za-z0-9_-]{1,})", text)
    if match:
        return match.group(1)
    match = re.search(r"(?:产品参数|产品型号)\s*[:\uff1a]?\s*([A-Za-z][A-Za-z0-9_-]{1,})", text)
    return match.group(1) if match else ""


def _model_key(value: object) -> str:
    """统一大小写并移除分隔符，仅保留英文字母和数字以便跨来源匹配。"""
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _clean_markdown(value: str) -> str:
    """去掉字段值中的星号和反引号，保留可读文本。"""
    return re.sub(r"[*`]+", "", value).strip()


def _unique(values: list[str]) -> list[str]:
    """去除首尾空白和空项，按首次出现顺序去重。"""
    return list(dict.fromkeys(value.strip() for value in values if value and value.strip()))


def _join_values(first: str, second: str) -> str:
    """合并两项非空说明，相同内容只展示一次。"""
    return "; ".join(_unique([first, second]))
