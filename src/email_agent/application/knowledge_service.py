"""知识文件管理应用服务。"""

import base64
import json
import os
import re
import tempfile
from pathlib import Path

from email_agent.infrastructure.knowledge.loaders import KnowledgeBase


class KnowledgeService:
    """管理知识文档及结构化条目，在文件变更后同步更新检索索引。"""

    # 上传或表单生成的单个文件默认不得超过 20 MiB。
    DEFAULT_MAX_FILE_BYTES = 20 * 1024 * 1024
    # 知识表单生成的 Markdown 首行前缀，用于识别元数据版本。
    ARTICLE_MARKER = "<!-- email-ai-agent:structured-knowledge:v1 "
    # 表单允许提交的问题分类。
    ARTICLE_CATEGORIES = {
        "技术参数咨询",
        "安装配置",
        "使用指导",
        "故障排查",
        "网络连接",
        "软件固件",
        "兼容性问题",
    }
    # 必填字段及其校验提示使用的中文名称。
    ARTICLE_REQUIRED = {
        "question_id": "问题编号",
        "title": "问题标题",
        "category": "问题分类",
        "product_type": "适用产品类型",
        "standard_question": "中文标准问题",
        "keywords": "检索关键词",
        "risk": "操作风险",
        "english_reply": "标准英文回复参考",
    }
    # 可重复填写的文本字段，每个字段最多允许 50 个非空项。
    ARTICLE_LIST_FIELDS = (
        "applicable_models",
        "excluded_models",
        "english_expressions",
        "chinese_expressions",
        "conditions",
        "causes",
        "general_steps",
        "required_information",
        "escalation_conditions",
        "reply_restrictions",
    )

    def __init__(
        self,
        knowledge_dir: Path,
        retriever,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        health_reporter=None,
    ):
        """指定知识目录、索引服务、单文件大小限制和可选的健康事件记录器。"""
        # 知识文件的根目录，相对路径以此为起点。
        self.knowledge_dir = Path(knowledge_dir)
        # 提供索引重建、已收录来源及检索统计。
        self.retriever = retriever
        # 单个文件允许写入的最大字节数。
        self.max_file_bytes = int(max_file_bytes)
        # 记录索引更新结果，便于发现解析异常或向量缺失。
        self.health_reporter = health_reporter

    def _raw_rebuild(self):
        """直接重建索引，供文件回滚时恢复，不另记监控事件。"""
        return self.retriever.rebuild()

    def _monitored_rebuild(self, validator=None):
        """校验索引重建结果并上报健康事件，向量降级时保留本地索引。"""
        try:
            result = self._raw_rebuild()
            if getattr(result, "errors", None):
                raise ValueError("文档解析失败：" + "；".join(result.errors))
            if validator:
                validator(result)
        except Exception as exc:
            if self.health_reporter:
                self.health_reporter.failure("knowledge", "rebuild", exc)
            raise
        if self.health_reporter:
            # 本地索引已成功更新，向量服务中断时保留新资料并让监控提示补建向量。
            if getattr(self.retriever, "last_rebuild", {}).get("status") == "degraded":
                self.health_reporter.failure(
                    "knowledge", "rebuild", RuntimeError("向量索引未同步，请恢复后重新构建")
                )
            else:
                self.health_reporter.success("knowledge", "rebuild")
        return result

    def rebuild(self):
        """主动重建知识索引并登记运行结果。"""
        return self._monitored_rebuild()

    def list_files(self):
        """递归列出支持的知识文件，按相对路径忽略大小写排序。"""
        return sorted(
            [
                path
                for path in self.knowledge_dir.rglob("*")
                if path.is_file() and path.suffix.lower() in KnowledgeBase.SUPPORTED_SUFFIXES
            ],
            key=lambda path: path.relative_to(self.knowledge_dir).as_posix().casefold(),
        )

    def relative_name(self, path: Path) -> str:
        """将文档路径转换为使用正斜线的库内相对名称。"""
        return path.relative_to(self.knowledge_dir).as_posix()

    def resolve_knowledge_path(self, relative_name: str) -> Path:
        """解析知识文件的相对路径，拒绝越出根目录的请求。"""
        relative = Path(str(relative_name or ""))
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ValueError("Invalid knowledge file path")
        # 解析符号链接后再检查实际归属，防止通过目录内的链接访问知识库之外的文件。
        path = (self.knowledge_dir / relative).resolve()
        if self.knowledge_dir.resolve() not in path.parents:
            raise ValueError("Invalid knowledge file path")
        return path

    @staticmethod
    def safe_name(filename: str) -> str:
        """移除上传文件的目录部分、非法字符和末尾的点或空格。"""
        raw = Path(filename or "").name.strip()
        return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw).rstrip(". ")

    def upload(self, uploads) -> int:
        """校验并索引整批上传文件，保存或索引失败时撤回本批已写入的文件。"""
        uploads = [upload for upload in uploads if self.safe_name(getattr(upload, "filename", ""))]
        if not uploads:
            raise ValueError("请选择至少一个知识文件")

        # 整批文件先完成名称与格式检查，忽略大小写比较，避免同名文件相互覆盖。
        prepared, batch_names = [], set()
        for upload in uploads:
            name = self.safe_name(upload.filename)
            if Path(name).suffix.lower() not in KnowledgeBase.SUPPORTED_SUFFIXES:
                raise ValueError(f"不支持的知识文件：{upload.filename}")
            normalized = name.casefold()
            if normalized in batch_names:
                raise ValueError(f"本次选择中存在重名文件：{name}")
            batch_names.add(normalized)
            target = self.knowledge_dir / name
            if target.exists():
                raise ValueError(f"文件已存在：{name}")
            prepared.append((upload, target))

        saved = []
        try:
            for upload, target in prepared:
                upload.save(target)
                saved.append(target)
                size = target.stat().st_size
                if size <= 0:
                    raise ValueError(f"文件内容为空：{target.name}")
                if size > self.max_file_bytes:
                    raise ValueError(f"单个文件不能超过 20MB：{target.name}")

            # 文件可读取也可能没有有效内容，需确认每个来源都至少生成一个索引条目。
            def validate_sources(_result):
                """确认每个新文件都在重建后的索引中留下有效条目。"""
                indexed_sources = {entry["source"] for entry in self.retriever.entries}
                missing_sources = [
                    target.name for _, target in prepared if target.name not in indexed_sources
                ]
                if missing_sources:
                    raise ValueError("以下文件没有可索引的有效内容：" + "、".join(missing_sources))

            self._monitored_rebuild(validate_sources)
            return len(saved)
        except Exception:
            # 撤回本次已保存的文件并重建原索引，回滚结果不覆盖此前上报的重建失败。
            for path in saved:
                path.unlink(missing_ok=True)
            self._raw_rebuild()
            raise

    def is_editable_article(self, path: Path) -> bool:
        """根据扩展名和首行元数据标记判断能否使用知识表单编辑。"""
        if Path(path).suffix.lower() != ".md":
            return False
        try:
            first_line = Path(path).read_text(encoding="utf-8-sig").splitlines()[0]
            return first_line.startswith(self.ARTICLE_MARKER) and first_line.endswith(" -->")
        except (OSError, IndexError, UnicodeError):
            return False

    @staticmethod
    def _clean_text(value, limit=10000) -> str:
        """移除空字符及首尾空白，清理后仍超出字符上限时拒绝保存。"""
        text = str(value or "").replace("\x00", "").strip()
        if len(text) > limit:
            raise ValueError(f"单个字段不能超过 {limit} 个字符")
        return text

    def normalize_article(self, data) -> dict:
        """校验问题编号和必填项，整理列表、分型号方案及来源字段。"""
        if not isinstance(data, dict):
            raise ValueError("知识内容必须是对象")
        article = {key: self._clean_text(data.get(key)) for key in self.ARTICLE_REQUIRED}
        missing = [label for key, label in self.ARTICLE_REQUIRED.items() if not article[key]]
        if missing:
            raise ValueError("请填写必填项：" + "、".join(missing))
        if article["category"] not in self.ARTICLE_CATEGORIES:
            raise ValueError("问题分类不在允许范围内")
        article["question_id"] = re.sub(r"\s+", "-", article["question_id"])
        if not re.fullmatch(r"[A-Za-z0-9._-]{2,40}", article["question_id"]):
            raise ValueError("问题编号只能包含字母、数字、点、下划线和连字符，长度为 2–40")
        for field in self.ARTICLE_LIST_FIELDS:
            value = data.get(field, [])
            if value is None:
                value = []
            if not isinstance(value, list):
                raise ValueError(f"字段 {field} 必须是列表")
            article[field] = [text for item in value if (text := self._clean_text(item, 2000))]
            if len(article[field]) > 50:
                raise ValueError(f"字段 {field} 最多填写 50 项")
        variants = data.get("model_solutions", []) or []
        if not isinstance(variants, list) or len(variants) > 20:
            raise ValueError("分型号解决方案格式无效或数量过多")
        article["model_solutions"] = []
        for item in variants:
            if not isinstance(item, dict):
                raise ValueError("分型号解决方案必须是对象列表")
            model = self._clean_text(item.get("model"), 500)
            steps = item.get("steps", []) or []
            if not isinstance(steps, list):
                raise ValueError("分型号解决步骤必须是列表")
            steps = [text for step in steps if (text := self._clean_text(step, 2000))]
            if model and steps:
                article["model_solutions"].append({"model": model, "steps": steps[:50]})
        source = data.get("source", {}) or {}
        if not isinstance(source, dict):
            raise ValueError("知识来源格式无效")
        article["source"] = {
            key: self._clean_text(source.get(key), 500) for key in ("name", "version", "maintainer")
        }
        return article

    def article_filename(self, article: dict) -> str:
        """以问题编号和截短的标题生成适用于本地文件系统的文档名。"""
        title = re.sub(r"\s+", "_", article["title"])
        title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).strip("._ ")
        title = title[:80].rstrip("._ ") or "知识条目"
        return self.safe_name(f"{article['question_id']}_{title}.md")

    @staticmethod
    def _section(lines: list[str], title: str, content: str):
        """仅在内容非空时向 Markdown 追加二级标题和正文。"""
        if content:
            lines.extend([f"## {title}", "", content, ""])

    @staticmethod
    def _list(items: list[str], ordered=False) -> str:
        """将条目渲染为项目符号列表或带步骤编号的有序列表。"""
        return "\n".join(
            f"{index + 1}. {item}" if ordered else f"- {item}" for index, item in enumerate(items)
        )

    def render_article(self, data) -> tuple[dict, str, str]:
        """返回规范化表单、文件名及含可还原元数据的 Markdown 正文。"""
        article = self.normalize_article(data)
        # 首行编码保留完整表单字段，重新编辑时无需从 Markdown 正文反推列表和型号分组。
        metadata = base64.urlsafe_b64encode(
            json.dumps(article, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
        lines = [
            f"{self.ARTICLE_MARKER}{metadata} -->",
            "",
            f"# {article['question_id']} {article['title']}",
            "",
        ]
        scalar_sections = (
            ("问题编号", article["question_id"]),
            ("问题标题", article["title"]),
            ("问题分类", article["category"]),
            ("适用产品类型", article["product_type"]),
        )
        for title, content in scalar_sections:
            self._section(lines, title, content)
        list_sections = (
            ("适用型号", "applicable_models", False),
            ("不适用型号", "excluded_models", False),
            ("客户常见英文表达", "english_expressions", False),
            ("客户常见中文表达", "chinese_expressions", False),
        )
        for title, key, ordered in list_sections:
            self._section(lines, title, self._list(article[key], ordered))
        self._section(lines, "中文标准问题", article["standard_question"])
        self._section(lines, "检索关键词", article["keywords"])
        for title, key in (("故障判断条件", "conditions"), ("已确认的可能原因", "causes")):
            self._section(lines, title, self._list(article[key]))
        self._section(lines, "通用解决方案", self._list(article["general_steps"], True))
        if article["model_solutions"]:
            lines.extend(["## 分型号解决方案", ""])
            for solution in article["model_solutions"]:
                lines.extend(
                    [f"### {solution['model']}", "", self._list(solution["steps"], True), ""]
                )
        self._section(lines, "操作风险", article["risk"])
        for title, key in (
            ("需要客户补充的信息", "required_information"),
            ("转人工条件", "escalation_conditions"),
            ("禁止回复或限制条件", "reply_restrictions"),
        ):
            self._section(lines, title, self._list(article[key]))
        reply = re.sub(
            r"\n\s*Technical Support\s*$", "", article["english_reply"], flags=re.I
        ).strip()
        self._section(lines, "标准英文回复参考", f"{reply}\n\nTechnical Support")
        source_lines = []
        for label, key in (
            ("来源名称", "name"),
            ("版本或日期", "version"),
            ("维护人", "maintainer"),
        ):
            if article["source"][key]:
                source_lines.append(f"- {label}：{article['source'][key]}")
        self._section(lines, "知识来源", "\n".join(source_lines))
        markdown = "\n".join(lines).strip() + "\n"
        if len(markdown.encode("utf-8")) > self.max_file_bytes:
            raise ValueError("生成的知识文档不能超过 20MB")
        return article, self.article_filename(article), markdown

    def read_article(self, filename: str) -> dict:
        """从文件首行还原并重新校验知识表单，元数据无效时拒绝编辑。"""
        path = self._article_path(filename)
        if not path.is_file():
            raise FileNotFoundError("知识文件不存在")
        if not self.is_editable_article(path):
            raise ValueError("该文件不是由知识表单生成，不能在表单中编辑")
        marker = path.read_text(encoding="utf-8-sig").splitlines()[0]
        encoded = marker[len(self.ARTICLE_MARKER) : -4]
        try:
            data = json.loads(base64.urlsafe_b64decode(encoded.encode("ascii")).decode("utf-8"))
        except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("知识表单元数据损坏") from exc
        return {"filename": path.name, "article": self.normalize_article(data)}

    def _article_path(self, filename: str) -> Path:
        """限定表单编辑的目标为知识库根目录中的 Markdown 文件名。"""
        name = self.safe_name(filename)
        if not name or name != filename or Path(name).suffix.lower() != ".md":
            raise ValueError("知识文件名无效")
        path = self.knowledge_dir / name
        if path.parent.resolve() != self.knowledge_dir.resolve():
            raise ValueError("知识文件路径无效")
        return path

    def save_article(self, data, original_filename: str = None) -> dict:
        """原子替换知识文件并验证索引，失败时尝试恢复原文件和索引。"""
        article, filename, markdown = self.render_article(data)
        target = self._article_path(filename)
        original = self._article_path(original_filename) if original_filename else None
        if original:
            if not original.is_file():
                raise FileNotFoundError("知识文件不存在")
            if not self.is_editable_article(original):
                raise ValueError("该文件不是由知识表单生成，不能覆盖")
            if target != original and target.exists():
                raise ValueError(f"文件已存在：{target.name}")
        elif target.exists():
            raise ValueError(f"文件已存在：{target.name}")

        # 标题变化可能导致文件改名。保留原文件内容，索引校验失败时按原名恢复。
        old_content = original.read_bytes() if original else None
        temporary = None
        try:
            self.knowledge_dir.mkdir(parents=True, exist_ok=True)
            # 在目标目录写完临时文件再原子替换，避免检索器读到只写了一半的正文。
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                newline="\n",
                dir=self.knowledge_dir,
                suffix=".tmp",
                delete=False,
            ) as handle:
                handle.write(markdown)
                temporary = Path(handle.name)
            os.replace(temporary, target)
            if original and original != target:
                original.unlink()

            def validate_source(_result):
                """确认生成的表单文档已被检索器收录。"""
                if target.name not in {entry["source"] for entry in self.retriever.entries}:
                    raise ValueError("生成的文档没有可索引的有效内容")

            self._monitored_rebuild(validate_source)
            return {
                "filename": target.name,
                "article": article,
                "markdown": markdown,
                "index": self.retriever.get_stats(),
            }
        except Exception:
            if temporary:
                temporary.unlink(missing_ok=True)
            target.unlink(missing_ok=True)
            if original and old_content is not None:
                original.write_bytes(old_content)
            self._raw_rebuild()
            raise

    def delete(self, names: list[str]) -> int:
        """跳过越界或不支持的文件，删除后重建索引并返回删除数量。"""
        deleted = 0
        for name in names:
            try:
                path = self.resolve_knowledge_path(name)
            except ValueError:
                continue
            if path.is_file() and path.suffix.lower() in KnowledgeBase.SUPPORTED_SUFFIXES:
                path.unlink()
                deleted += 1
        self._monitored_rebuild()
        return deleted
