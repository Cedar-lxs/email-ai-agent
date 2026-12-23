"""适用于普通邮件附件的安全本地存储与受限文本提取。"""

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from email_agent.domain.models import EmailAttachment


@dataclass(frozen=True)
class StoredAttachment:
    """已保存的普通附件，提取结果和原始文件分开记录。"""

    attachment_id: str  # 关联下载请求和附件清单的标识
    filename: str  # 审核时展示的文件名
    content_type: str  # 选择提取方式所依据的 MIME 类型
    source: str  # 附件在原始邮件中的呈现方式
    path: str  # 原件的本地存储位置
    size_bytes: int  # 原件的字节数
    extracted_text: str = ""  # 按单文件字符上限保留的正文预览
    extraction_status: str = "not_extracted"  # 区分已提取、仅记录元数据或提取失败
    extraction_error: str = ""  # 解析失败、解码异常或文本截断的说明
    metadata: dict[str, Any] = field(default_factory=dict)  # 过滤原始载荷后的扩展信息


class AttachmentStorage:
    """按来信隔离普通附件的存储位置，限制单个文件的提取量。"""

    PDF_TYPES = {"application/pdf"}  # 使用 PDF 文本解析器的类型
    # 使用 Word 段落解析器的类型
    DOCX_TYPES = {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }
    # 使用工作簿解析器的类型
    XLSX_TYPES = {
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
    TEXT_TYPES = {"text/csv", "text/plain"}  # 可按 UTF-8 文本读取的类型

    def __init__(self, root: Path, config: dict | None = None):
        """从配置读取数量、文件大小和提取字符数三项独立限制。"""
        self.root = Path(root)  # 所有来信附件的存储根目录
        self.config = config or {}  # 普通附件的保存和文本提取配置
        # 单封邮件允许处理的附件数量上限。
        self.max_attachments_per_email = int(self.config.get("max_attachments_per_email", 8))
        # 单个附件允许保存的最大字节数。
        self.max_attachment_bytes = int(self.config.get("max_attachment_bytes", 10 * 1024 * 1024))
        # 每个文件可保留的正文字符数，超出时记录截断提示。
        self.max_extracted_chars = max(0, int(self.config.get("max_extracted_chars", 12000)))

    def save(
        self, message_id: str, attachments: list[EmailAttachment]
    ) -> tuple[list[StoredAttachment], list[str]]:
        """校验并保存附件，分别返回已保存的文件和超限等处理错误。"""
        message_dir = self._message_dir(message_id)
        message_dir.mkdir(parents=True, exist_ok=True)
        stored, errors = [], []
        for index, item in enumerate(attachments, 1):
            if index > self.max_attachments_per_email:
                errors.append(f"{item.filename} 超过单封邮件附件数量限制")
                continue
            size = len(item.data)
            if size > self.max_attachment_bytes:
                errors.append(f"{item.filename} 超过附件大小限制")
                continue

            target = self._unique_path(message_dir, item.filename, item.attachment_id)
            # 先保留原件。即使正文提取失败，审核人员仍可从附件清单中下载文件。
            target.write_bytes(item.data)
            extracted_text, status, extraction_error = self._extract(item, target)
            stored.append(
                StoredAttachment(
                    attachment_id=item.attachment_id,
                    filename=target.name,
                    content_type=item.content_type,
                    source=item.source,
                    path=str(target),
                    size_bytes=target.stat().st_size,
                    extracted_text=extracted_text,
                    extraction_status=status,
                    extraction_error=extraction_error,
                    metadata=self._safe_metadata(item.metadata),
                )
            )
        return stored, errors

    @staticmethod
    def manifest(stored: list[StoredAttachment]) -> list[dict]:
        """将文件位置、有限的文本预览及提取状态整理为可持久化的附件清单。"""
        return [
            {
                "attachment_id": item.attachment_id,
                "filename": item.filename,
                "content_type": item.content_type,
                "source": item.source,
                "path": item.path,
                "size_bytes": item.size_bytes,
                "extracted_text": item.extracted_text,
                "extraction_status": item.extraction_status,
                "extraction_error": item.extraction_error,
                "metadata": item.metadata,
            }
            for item in stored
        ]

    def _message_dir(self, message_id: str) -> Path:
        """根据邮件 ID 摘要生成子目录，解析后的目录必须仍在附件根目录下。"""
        digest = hashlib.sha256(str(message_id or "unknown").encode("utf-8")).hexdigest()[:32]
        directory = (self.root / digest).resolve()
        root = self.root.resolve()
        if directory.parent != root:
            raise ValueError("附件目录路径越界")
        return directory

    def _unique_path(self, directory: Path, filename: str, attachment_id: str) -> Path:
        """结合文件名和附件标识生成存储路径，拒绝指向邮件目录之外的路径。"""
        clean = self._safe_filename(filename)
        stem = Path(clean).stem[:80] or "attachment"
        suffix = Path(clean).suffix.lower()[:10] or ".bin"
        item_digest = hashlib.sha256(str(attachment_id).encode("utf-8")).hexdigest()[:8]
        # 同一封邮件可能有多个同名附件，文件名附加附件 ID 的摘要以区分。
        target = (directory / f"{stem}-{item_digest}{suffix}").resolve()
        if directory.resolve() not in target.parents:
            raise ValueError("附件文件路径越界")
        return target

    @staticmethod
    def _safe_filename(filename: str) -> str:
        """去除文件名中的路径和不支持字符，缺少有效名称时使用默认文件名。"""
        name = Path(str(filename or "")).name.strip()
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" ._")
        return name or "attachment.bin"

    def _extract(self, item: EmailAttachment, path: Path) -> tuple[str, str, str]:
        """根据文件类型提取正文，分别返回预览、处理状态及失败或截断说明。"""
        content_type = item.content_type.lower().split(";", 1)[0].strip()
        # 探测上限之外的一个字符。超限时仍保留预览，同时阻止普通邮件直接发送。
        probe_limit = self.max_extracted_chars + 1
        try:
            if content_type in self.PDF_TYPES:
                text = self._extract_pdf(path, probe_limit)
            elif content_type in self.DOCX_TYPES:
                text = self._extract_docx(path, probe_limit)
            elif content_type in self.XLSX_TYPES:
                text = self._extract_xlsx(path, probe_limit)
            elif content_type in self.TEXT_TYPES or path.suffix.lower() in {".csv", ".txt"}:
                text = item.data[: probe_limit * 4].decode("utf-8", errors="replace")
            else:
                # 未支持的格式只登记元数据，和解析器执行失败分开记录。
                return "", "metadata_only", ""
        except Exception as exc:
            return "", "extraction_failed", str(exc)
        if len(text) > self.max_extracted_chars:
            return text[: self.max_extracted_chars], "extracted", "附件提取文本已截断"
        if "\ufffd" in text or "\x00" in text:
            return text, "extracted", "附件含无法正确解码的内容"
        return text, "extracted", ""

    @staticmethod
    def _extract_pdf(path: Path, max_chars: int) -> str:
        """在字符预算内逐页提取 PDF 可读文本，不对扫描图片执行文字识别。"""
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        lines = []
        total = 0
        for page in reader.pages:
            if total >= max_chars:
                break
            text = page.extract_text() or ""
            if not text:
                continue
            lines.append(text[: max_chars - total])
            total += len(lines[-1])
        return "\n".join(lines)

    @staticmethod
    def _safe_metadata(value) -> dict[str, Any]:
        """从扩展属性中移除二进制内容和原始载荷字段。"""
        if not isinstance(value, dict):
            return {}

        def clean(item):
            """递归清理嵌套字典和列表，避免把附件原件写入清单。"""
            if isinstance(item, (bytes, bytearray, memoryview)):
                return None
            if isinstance(item, dict):
                cleaned = {}
                for key, child in item.items():
                    if str(key).lower() in {"data", "payload", "content", "raw"}:
                        continue
                    cleaned_child = clean(child)
                    if cleaned_child is not None:
                        cleaned[str(key)[:80]] = cleaned_child
                return cleaned
            if isinstance(item, (list, tuple)):
                cleaned_items = [clean(child) for child in item[:20]]
                return [child for child in cleaned_items if child is not None]
            if isinstance(item, (str, int, float, bool)) or item is None:
                return item[:500] if isinstance(item, str) else item
            return str(item)[:200]

        return clean(value) or {}

    @staticmethod
    def _extract_docx(path: Path, max_chars: int) -> str:
        """按文档顺序提取正文及表格内段落，达到字符预算时停止。"""
        from docx import Document
        from docx.oxml.ns import qn
        from docx.text.paragraph import Paragraph

        document = Document(str(path))
        lines = []
        total = 0
        # document.paragraphs 不含表格。按文档顺序读取所有正文段落，包含嵌套单元格。
        for node in document.element.body.iter(qn("w:p")):
            text = Paragraph(node, document).text
            if not text:
                continue
            remaining = max_chars - total
            if remaining <= 0:
                break
            lines.append(text[:remaining])
            total += len(lines[-1])
        return "\n".join(lines)

    @staticmethod
    def _extract_xlsx(path: Path, max_chars: int) -> str:
        """只读提取非空单元格及对应工作表名，公式使用文件中已有的缓存结果。"""
        from openpyxl import load_workbook

        # 只读取表格中已保存的值。公式单元格若没有缓存结果，在这里会读到空值。
        workbook = load_workbook(str(path), read_only=True, data_only=True)
        try:
            rows = []
            total = 0
            for worksheet in workbook.worksheets:
                if total >= max_chars:
                    break
                # 只有工作表名时仍视为空附件，避免无可读内容的工作簿自动通过。
                include_title = True
                for row in worksheet.iter_rows(values_only=True):
                    if total >= max_chars:
                        break
                    if not any(value is not None and str(value).strip() for value in row):
                        continue
                    if include_title:
                        rows.append(f"[{worksheet.title}]"[: max_chars - total])
                        total += len(rows[-1])
                        include_title = False
                    line = ",".join("" if value is None else str(value) for value in row)
                    rows.append(line[: max_chars - total])
                    total += len(rows[-1])
            return "\n".join(rows)
        finally:
            workbook.close()


def format_attachment_context(stored: list[StoredAttachment], max_chars: int) -> str:
    """汇总各附件文件名和可读文本，再应用整封邮件的上下文字符上限。"""
    if max_chars <= 0:
        return ""
    # 单个文件的提取限额和整封邮件的上下文限额分别生效。
    parts = []
    for item in stored:
        if not item.extracted_text:
            continue
        parts.append(f"{item.filename}: {item.extracted_text}")
    return "\n".join(parts)[:max_chars]
