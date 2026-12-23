"""多格式知识文档加载、结构化切块与去重。"""

import hashlib
import json
import re
from pathlib import Path

from email_agent.domain.models import KnowledgeChunk


class KnowledgeBase:
    """将不同来源的知识文件加载为去重的问答条目和可索引片段。"""

    SUPPORTED_SUFFIXES = {".json", ".txt", ".md", ".docx", ".xlsx"}  # 目录扫描和版本检查共同认可的知识文档扩展名。

    def __init__(
        self,
        knowledge_dir: str = None,
        chunk_size: int = 900,
        chunk_overlap: int = 120,
        min_chunk_chars: int = 20,
    ):
        """约束分片参数，记录源文件版本并加载目录下可识别的资料。"""
        # 递归扫描的知识根目录，也是来源相对路径的基准
        self.knowledge_dir = Path(knowledge_dir or Path(__file__).parent / "knowledge")
        self.knowledge_dir.mkdir(parents=True, exist_ok=True)
        self.chunk_size = max(200, int(chunk_size))  # 单片字符数上限，配置值至少为 200
        # 相邻片段重叠字符数，最多为片长的一半
        self.chunk_overlap = min(max(0, int(chunk_overlap)), self.chunk_size // 2)
        self.min_chunk_chars = max(1, int(min_chunk_chars))  # 正文进入索引所需的最少字符数
        self.entries: list[dict] = []  # 供关键词检索和知识管理使用的问答记录
        self.chunks: list[KnowledgeChunk] = []  # 与问答条目对应的向量索引输入
        self.load_errors: list[str] = []  # 单个文件加载失败时保留的诊断信息
        self._seen_hashes: set[str] = set()  # 已接收正文的摘要集合，用于跨文件去重
        self.revision = self._source_revision()  # 本次加载时的文件元数据快照，用于发现后续改动
        self._load()

    def _source_revision(self):
        """仅检查受支持文件的元数据，避免每封邮件都重新解析文档或计算向量。"""
        files = []
        for path in sorted(self.knowledge_dir.rglob("*")):
            if path.suffix.lower() in self.SUPPORTED_SUFFIXES and path.is_file():
                info = path.stat()
                files.append((path, info.st_ino, info.st_size, info.st_mtime_ns))
        return tuple(files)

    def is_current(self) -> bool:
        """比较源文件元数据，判断当前内存快照是否仍可复用。"""
        return self.revision == self._source_revision()

    def refreshed(self):
        """文件未变化时复用当前实例，有变化则按原分片配置重新加载。"""
        if self.is_current():
            return self
        return KnowledgeBase(
            self.knowledge_dir, self.chunk_size, self.chunk_overlap, self.min_chunk_chars
        )

    def _load(self):
        """按路径顺序扫描支持的文件，保留单个文件的错误并继续加载其他资料。"""
        self.entries, self.chunks, self.load_errors, self._seen_hashes = [], [], [], set()
        for path in sorted(self.knowledge_dir.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in self.SUPPORTED_SUFFIXES:
                continue
            # 词汇表和产品表若已有转换后的检索文件，只加载转换版，避免重复索引。
            if (
                path.name in {"glossary.json", "products.json"}
                and path.with_suffix(".vector.json").is_file()
            ):
                continue
            try:
                getattr(self, f"_load_{path.suffix.lower()[1:]}")(path)
            except Exception as exc:
                message = f"加载 {path.name} 失败: {exc}"
                self.load_errors.append(message)
                print(f"[KB Warning] {message}")

    def _load_json(self, path: Path):
        """读取问答数组或包含 entries 的对象，跳过没有有效答案的记录。"""
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            data = data.get("entries")
        if not isinstance(data, list):
            raise ValueError("JSON 顶层必须是数组，或包含 entries 数组")
        for index, item in enumerate(data, 1):
            if not isinstance(item, dict) or not str(item.get("answer", "")).strip():
                continue
            keywords = item.get("keywords", [])
            if not isinstance(keywords, list):
                keywords = [keywords]
            metadata = item.get("metadata", {})
            if not isinstance(metadata, dict):
                metadata = {}
            self._add_chunks(
                str(item.get("question", path.stem)),
                str(item["answer"]),
                path,
                str(item.get("section", f"第 {index} 条")),
                keywords,
                {"kind": "qa", **metadata},
            )

    def _load_txt(self, path: Path):
        """以文件名作为标题和章节，将纯文本切分为可检索内容。"""
        self._add_chunks(path.stem, path.read_text(encoding="utf-8-sig"), path, path.stem)

    def _load_md(self, path: Path):
        """按 Markdown 标题层级划分章节，再对每节正文分片。"""
        text = path.read_text(encoding="utf-8-sig").strip()
        text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL).strip()
        for title, content in self._markdown_sections(text, path.stem):
            self._add_chunks(title, content, path, title, metadata={"kind": "markdown"})

    def _load_docx(self, path: Path):
        """按 Word 标题样式组织正文，表格内容另外提取以保留出处。"""
        try:
            from docx import Document
        except ImportError as exc:
            raise RuntimeError("需要安装 python-docx") from exc
        document = Document(path)
        title, blocks = path.stem, []
        for paragraph in document.paragraphs:
            text = paragraph.text.strip()
            if not text:
                continue
            style = (paragraph.style.name if paragraph.style else "").lower()
            if style.startswith("heading") or style.startswith("标题"):
                if blocks:
                    self._add_chunks(
                        title, "\n\n".join(blocks), path, title, metadata={"kind": "docx"}
                    )
                title, blocks = text, []
            else:
                blocks.append(text)
        if blocks:
            self._add_chunks(title, "\n\n".join(blocks), path, title, metadata={"kind": "docx"})
        for number, table in enumerate(document.tables, 1):
            rows = [[self._cell(cell.text) for cell in row.cells] for row in table.rows]
            rows = [row for row in rows if any(row)]
            if not rows:
                continue
            header = " | ".join(rows[0])
            for start in range(1, len(rows), 4):
                end = min(start + 4, len(rows))
                content = "\n".join([header] + [" | ".join(row) for row in rows[start:end]])
                section = f"表格 {number}（第 {start + 1}-{end} 行）"
                self._add_chunks(
                    section, content, path, section, metadata={"kind": "table", "table": number}
                )

    def _load_xlsx(self, path: Path):
        """只读遍历工作表，跳过空行，将表格内容转为可检索的知识片段。"""
        try:
            from openpyxl import load_workbook
        except ImportError as exc:
            raise RuntimeError("需要安装 openpyxl") from exc
        workbook = load_workbook(path, read_only=True, data_only=True)
        try:
            for sheet in workbook.worksheets:
                rows = [
                    [self._cell(value) for value in row]
                    for row in sheet.iter_rows(values_only=True)
                ]
                rows = [row for row in rows if any(row)]
                if not rows:
                    continue
                header = " | ".join(rows[0])
                for start in range(1, len(rows), 4):
                    end = min(start + 4, len(rows))
                    content = "\n".join([header] + [" | ".join(row) for row in rows[start:end]])
                    section = f"{sheet.title}（第 {start + 1}-{end} 行）"
                    self._add_chunks(
                        section,
                        content,
                        path,
                        section,
                        metadata={
                            "kind": "xlsx",
                            "sheet": sheet.title,
                            "row_start": start + 1,
                            "row_end": end,
                        },
                    )
        finally:
            workbook.close()

    def _add_chunks(
        self, title: str, text: str, path: Path, section: str, keywords=None, metadata=None
    ):
        """对章节正文切块，多片时在章节名中标明片段序号。"""
        pieces = self._chunks(text)
        for number, piece in enumerate(pieces, 1):
            chunk_section = section if len(pieces) == 1 else f"{section}（片段 {number}）"
            self._add(title, piece, path, chunk_section, keywords, metadata)

    def _add(self, question, answer, path: Path, section, keywords=None, metadata=None):
        """排除过短或重复的正文，为问答条目和知识片段分配共同的标识。"""
        answer = re.sub(r"\n{3,}", "\n\n", str(answer)).strip()
        if len(answer) < self.min_chunk_chars:
            return
        # 按归一化后的答案跨文件去重，相同内容保留首次加载的来源。
        normalized = re.sub(r"\s+", " ", answer).strip().lower()
        content_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        if content_hash in self._seen_hashes:
            return
        self._seen_hashes.add(content_hash)
        identifiers = tuple(self._identifiers(f"{question} {answer}"))
        values = list(keywords or []) + list(identifiers)
        values = list(dict.fromkeys(str(value).strip() for value in values if str(value).strip()))
        source = path.relative_to(self.knowledge_dir).as_posix()
        stable = f"{source}\x1f{section}\x1f{content_hash}"
        chunk_id = hashlib.sha256(stable.encode("utf-8")).hexdigest()[:32]
        info = {
            "path": str(path),
            "mtime_ns": path.stat().st_mtime_ns,
            "identifiers": list(identifiers),
            **(metadata or {}),
        }
        self.entries.append(
            {
                "chunk_id": chunk_id,
                "question": str(question).strip(),
                "answer": answer,
                "keywords": values,
                "source": source,
                "section": str(section).strip(),
                "content_hash": content_hash,
                "metadata": info,
            }
        )
        self.chunks.append(
            KnowledgeChunk(
                chunk_id, answer, source, str(section).strip(), content_hash, identifiers, info
            )
        )

    def add_entry(self, question: str, answer: str, keywords: list = None):
        """为手工问答创建或更新 manual.txt 占位文件，仅将问答正文加入内存。"""
        synthetic = self.knowledge_dir / "manual.txt"
        synthetic.touch(exist_ok=True)
        self._add(question, answer, synthetic, question, keywords)

    def get_stats(self) -> dict:
        """汇总有效条目、来源分布、正文长度和文件加载错误。"""
        by_type = {}
        for entry in self.entries:
            suffix = Path(entry["source"]).suffix.lower() or "manual"
            by_type[suffix] = by_type.get(suffix, 0) + 1
        return {
            "entries": len(self.entries),
            "sources": len({e["source"] for e in self.entries}),
            "by_type": by_type,
            "errors": list(self.load_errors),
            "min_chars": min((len(e["answer"]) for e in self.entries), default=0),
            "max_chars": max((len(e["answer"]) for e in self.entries), default=0),
        }

    @staticmethod
    def _markdown_sections(text: str, default: str) -> list[tuple[str, str]]:
        """返回章节标题路径与正文，缺少标题时沿用默认章节名。"""
        sections, headings, lines, title = [], [], [], default
        for line in text.splitlines():
            match = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
            if not match:
                lines.append(line)
                continue
            content = "\n".join(lines).strip()
            if content:
                sections.append((title, content))
            level = len(match.group(1))
            headings = headings[: level - 1] + [re.sub(r"[*_`#]", "", match.group(2)).strip()]
            title, lines = " > ".join(headings), [line]
        content = "\n".join(lines).strip()
        if content:
            sections.append((title, content))
        return sections or [(default, text)]

    def _chunks(self, text: str) -> list[str]:
        """优先按段落组合正文，超长段落按字符切分，空间允许时保留前文。"""
        text = str(text).strip()
        if not text:
            return []
        blocks = [block.strip() for block in re.split(r"\n\s*\n", text) if block.strip()]
        chunks, current = [], ""
        for block in blocks:
            units = [block[i : i + self.chunk_size] for i in range(0, len(block), self.chunk_size)]
            for unit in units:
                candidate = f"{current}\n\n{unit}".strip() if current else unit
                if current and len(candidate) > self.chunk_size:
                    chunks.append(current)
                    # 尽量保留上个片段的末尾作为上下文，拼接后超长时优先保留新内容。
                    overlap = current[-self.chunk_overlap :] if self.chunk_overlap else ""
                    current = f"{overlap}\n\n{unit}".strip()
                    if len(current) > self.chunk_size:
                        current = unit
                else:
                    current = candidate
        if current:
            chunks.append(current)
        return chunks

    @staticmethod
    def _identifiers(text: str) -> list[str]:
        """提取并去重产品标识，过滤容易混入的版本号和题号。"""
        candidates = re.findall(
            r"(?i)(?<![a-z0-9])[a-z][a-z0-9]*(?:[-_/\.]?[a-z0-9]+)*(?![a-z0-9])",
            text,
        )
        values = []
        for value in candidates:
            normalized = value.lower().strip("-_/.")
            # 排除 V1.2、Q3 这类版本号和题号，避免它们触发型号匹配。
            if (
                len(normalized) > 1
                and any(char.isdigit() for char in normalized)
                and not re.fullmatch(r"(?:v|q)\d+(?:\.\d+)*", normalized)
            ):
                values.append(normalized)
        return list(dict.fromkeys(values))

    @staticmethod
    def _chinese_terms(text: str) -> list[str]:
        """提取中文匹配词并剔除停用词，按首次出现顺序去重。"""
        stop = {"请问", "您好", "一下", "多少", "什么", "怎么", "是否", "产品", "问题"}
        terms = []
        for sequence in re.findall(r"[\u4e00-\u9fff]{2,}", text):
            for size in (2, 3):
                terms.extend(sequence[i : i + size] for i in range(len(sequence) - size + 1))
        return list(dict.fromkeys(term for term in terms if term not in stop))

    @staticmethod
    def _cell(value) -> str:
        """将表格单元格转为单行文本，空值按空字符串处理。"""
        return "" if value is None else re.sub(r"\s+", " ", str(value)).strip()
