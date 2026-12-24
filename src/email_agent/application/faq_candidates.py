"""把合格的售后案例保存为本地候选，只有人工确认后才调用知识发布服务。"""

import hashlib
import json
import re
import sqlite3
import unicodedata
from contextlib import closing, contextmanager

from email_agent.application.faq_templates import extract_article, validate_article
from email_agent.application.knowledge_service import KnowledgeService
from email_agent.domain.support_types import normalize_intent
from email_agent.infrastructure.mail_scope import register_mail_scope

# 每页只读取少量完整草稿，避免审核列表一次加载全部回复。
_PAGE_SIZE = 10
# 允许筛选的审核状态，发布占位期间不可再次修改。
_STATES = ("pending", "publishing", "published", "rejected")


class FaqConflict(Exception):
    """源案例、候选版本或已发布问题发生冲突，需要重新核实。"""


class FaqCandidates:
    """管理提名、复核和发布，隔离候选草稿与正式可检索文档。"""

    def __init__(self, db, knowledge):
        """只创建候选表和去重索引，应用启动不扫描历史邮件。"""
        self.db_path = db.db_path  # 当前邮箱的 SQLite 文件。
        self.knowledge = knowledge  # 复用知识文件保存、索引校验和回滚服务。
        with closing(sqlite3.connect(self.db_path, timeout=15)) as conn, conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS faq_candidates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,  -- 独立候选编号，发布时不暴露原邮件编号
                    message_id TEXT,                       -- 仅用于本地核验，原件删除后解除关联
                    evidence TEXT NOT NULL,                -- 对应的一次投递或结案的摘要
                    origin TEXT NOT NULL,                  -- 人工好评、人工结案或主动提名
                    article TEXT NOT NULL,                 -- 仅含白名单字段的草稿 JSON
                    status TEXT NOT NULL DEFAULT 'pending', -- 审核状态
                    version INTEGER NOT NULL DEFAULT 1,    -- 防止并发覆盖
                    created_by TEXT NOT NULL,              -- 首次生成候选的操作人
                    updated_by TEXT NOT NULL,              -- 最近一次编辑或审核的操作人
                    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')), -- 最近操作时间
                    filename TEXT NOT NULL DEFAULT '',     -- 成功发布后的知识文件名
                    question_key TEXT,                     -- 发布期间独占的标准问题
                    UNIQUE(message_id, evidence)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS faq_unique_question ON faq_candidates(question_key);
                CREATE INDEX IF NOT EXISTS faq_review_queue ON faq_candidates(status, id DESC);
                -- SQLite 中替换原件可能只触发插入事件，删除和替换都需要清理原关联。
                CREATE TRIGGER IF NOT EXISTS faq_source_deleted AFTER DELETE ON processed_emails
                BEGIN
                    DELETE FROM faq_candidates WHERE message_id=OLD.message_id AND status IN ('pending','rejected');
                    UPDATE faq_candidates SET message_id=NULL WHERE message_id=OLD.message_id;
                END;
                CREATE TRIGGER IF NOT EXISTS faq_source_replaced AFTER INSERT ON processed_emails
                BEGIN
                    DELETE FROM faq_candidates WHERE message_id=NEW.message_id AND status IN ('pending','rejected');
                    UPDATE faq_candidates SET message_id=NULL WHERE message_id=NEW.message_id;
                END;
            """)

    @contextmanager
    def _connect(self, *, write=False):
        """独立数据库连接保证多线程安全，检查版本和修改记录共享一次写事务。"""
        with closing(sqlite3.connect(self.db_path, timeout=15)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            register_mail_scope(conn)
            yield conn

    @staticmethod
    def _source(conn, message_id, *, manual):
        """核实最新投递或明确结案凭证，只取可见的外部邮件，排除内部备注和未发草稿。"""
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        accounts = "SELECT lower(trim(value)) FROM app_settings WHERE key='mailbox_owner'"
        if "mail_jobs" in tables:
            accounts += " UNION SELECT lower(trim(account)) FROM mail_jobs"
        mail = conn.execute(
            f"""
            SELECT sender,subject,original_body,intent,status FROM processed_emails
            WHERE message_id=? AND status IN ('replied','escalated')
              AND trim(sender)<>'' AND lower(trim(sender)) NOT IN ({accounts})
              AND NOT mail_excluded(sender,subject,original_body,message_id)
            """,
            (message_id,),
        ).fetchone()
        if not mail or normalize_intent(mail["intent"]) in ("业务问题", "其他"):
            return None
        if mail["status"] == "replied" and {"mail_feedback", "outbound_deliveries"} <= tables:
            feedback = conn.execute(
                """
                SELECT code,status,actor FROM mail_feedback
                WHERE message_id=? ORDER BY version DESC LIMIT 1
            """,
                (message_id,),
            ).fetchone()
            if feedback and feedback["code"] != "correct":
                return None
            approved = feedback and feedback["status"] == "replied" and feedback["actor"].strip()
            if not approved and not manual:
                return None
            origin = "feedback" if approved else "manual"
            evidence = conn.execute(
                """
                SELECT id AS ref, body AS answer FROM outbound_deliveries
                WHERE business_message_id=? AND status='accepted'
                  AND lower(trim(recipient))=lower(trim(?))
                ORDER BY completed_at DESC, id DESC LIMIT 1
            """,
                (message_id, mail["sender"]),
            ).fetchone()
        elif (
            mail["status"] == "escalated" and {"manual_tickets", "manual_ticket_history"} <= tables
        ):
            origin = "resolved"
            evidence = conn.execute(
                """
                SELECT h.version AS ref, h.note AS answer
                FROM manual_tickets t JOIN manual_ticket_history h ON h.message_id=t.message_id
                WHERE t.message_id=? AND t.status='resolved' AND h.action='resolve'
                  AND trim(h.actor)<>''
                ORDER BY h.version DESC LIMIT 1
            """,
                (message_id,),
            ).fetchone()
        else:
            return None
        if (
            not evidence
            or not isinstance(evidence["answer"], str)
            or not evidence["answer"].strip()
        ):
            return None
        problem = f"{mail['subject'] or ''}\n{mail['original_body'] or ''}"
        # 摘要识别同一次结案或投递，内容变化时旧候选自动失去发布资格。
        signature = json.dumps([mail["status"], evidence["ref"], problem, evidence["answer"]])
        return {
            "origin": origin,  # 提名依据。
            "evidence": hashlib.sha256(signature.encode()).hexdigest(),  # 本地来源摘要。
            "problem": problem[:16000],  # 只传给本地技术标签提取器。
            "solution": evidence["answer"][:16000],  # 仅识别固定诊断动作。
            "intent": mail["intent"],  # 经过标准化后决定知识分类。
        }

    @staticmethod
    def _public(row):
        """只向审核页返回可编辑字段和状态，不包含原邮件、人员、评价或结案内容。"""
        return {
            **{
                key: row[key]
                for key in ("id", "origin", "status", "version", "updated_at", "filename")
            },
            "article": json.loads(row["article"]),
        }

    def capture(self, message_id: str, actor: str, *, manual=False):
        """同一依据只能提名一次，已拒绝或已发布的内容不能因重复事件重新进入待审。"""
        with self._connect(write=True) as conn:
            source = self._source(conn, message_id, manual=manual)
            if not source:
                return None
            article = extract_article(source["problem"], source["solution"], source["intent"])
            if not manual and not article["title"] and not article["general_steps"]:
                return None
            conn.execute(
                """
                INSERT INTO faq_candidates (message_id,evidence,origin,article,created_by,updated_by)
                VALUES (?,?,?,?,?,?) ON CONFLICT(message_id,evidence) DO NOTHING
            """,
                (
                    message_id,
                    source["evidence"],
                    source["origin"],
                    json.dumps(article, ensure_ascii=False),
                    actor,
                    actor,
                ),
            )
            row = conn.execute(
                "SELECT * FROM faq_candidates WHERE message_id=? AND evidence=?",
                (message_id, source["evidence"]),
            ).fetchone()
            return self._public(row)

    def availability(self, message_id: str):
        """邮件详情只查询提名资格和已有状态，不生成或披露候选正文。"""
        with self._connect() as conn:
            source = self._source(conn, message_id, manual=True)
            if not source:
                return {"eligible": False}
            row = conn.execute(
                "SELECT status FROM faq_candidates WHERE message_id=? AND evidence=?",
                (message_id, source["evidence"]),
            ).fetchone()
            return {"eligible": True, "status": row["status"] if row else ""}

    def source_id(self, key):
        """复核员主动核对原件时重新验证来源，列表和正式知识都不携带邮件编号。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT message_id,evidence,origin FROM faq_candidates WHERE id=? AND status='pending'",
                (key,),
            ).fetchone()
            if not row:
                return None
            source = self._source(conn, row["message_id"], manual=row["origin"] == "manual")
            if not source or source["evidence"] != row["evidence"]:
                return None
            return row["message_id"]

    def list_candidates(self, status="pending", page=1):
        """按状态分页列出当前邮箱的候选，默认只显示待复核。"""
        if status not in _STATES or type(page) is not int or not 1 <= page <= 1000000:
            raise ValueError("候选状态或页码无效")
        with self._connect() as conn:
            total = conn.execute(
                "SELECT COUNT(*) FROM faq_candidates WHERE status=?", (status,)
            ).fetchone()[0]
            rows = conn.execute(
                "SELECT * FROM faq_candidates WHERE status=? ORDER BY id DESC LIMIT ? OFFSET ?",
                (status, _PAGE_SIZE, (page - 1) * _PAGE_SIZE),
            )
            return {
                "items": [self._public(row) for row in rows],  # 当前页草稿。
                "total": total,  # 当前状态总条数。
                "page": page,  # 从 1 开始的页码。
                "page_size": _PAGE_SIZE,  # 固定页容量。
                "categories": sorted(KnowledgeService.ARTICLE_CATEGORIES),  # 编辑器可选的正式分类。
            }

    @staticmethod
    def _question_key(article):
        """按产品和标准问题分别匹配，忽略大小写、全半角、空白及标点。"""
        return "|".join(
            re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", article[key]).casefold())
            for key in ("product_type", "standard_question")
        )

    def _check_existing(self, question_key):
        """只对比现存的根目录表单知识，后台编辑或移除文件后按实际内容重新判断。"""
        for path in self.knowledge.knowledge_dir.glob("*.md"):
            if path.is_symlink() or not self.knowledge.is_editable_article(path):
                continue
            try:
                article = self.knowledge.read_article(path.name)["article"]
            except (FileNotFoundError, ValueError):
                # 不可编辑的旧格式、损坏元数据和检查期间移走的文件不参与字段比对。
                continue
            if self._question_key(article) == question_key:
                raise FaqConflict("知识库已有该产品的相同标准问题，请刷新后核对")

    def review(self, key, action, version, actor, *, article=None, confirmed=False):
        """检查源凭证、版本与人工确认，保存或拒绝草稿，发布前先独占该问题。"""
        if type(version) is not int or version < 1 or action not in ("save", "reject", "publish"):
            raise ValueError("请指定有效的操作和候选版本")
        if action == "publish" and confirmed is not True:
            raise ValueError("请先人工确认技术内容准确并且不含客户信息")
        with self._connect(write=True) as conn:
            row = conn.execute("SELECT * FROM faq_candidates WHERE id=?", (key,)).fetchone()
            if not row:
                raise LookupError("候选不存在")
            if row["version"] != version or row["status"] != "pending":
                raise FaqConflict("候选已被处理，请刷新后重试")
            content = row["article"]
            state = "rejected" if action == "reject" else "pending"
            question_key = None
            if action != "reject":
                draft = validate_article(article)
                content = json.dumps(draft, ensure_ascii=False)
            if action == "publish":
                source = self._source(conn, row["message_id"], manual=row["origin"] == "manual")
                if not source or source["evidence"] != row["evidence"]:
                    raise FaqConflict("原案例已变更或不再符合条件，请重新核实并拒绝旧候选")
                if not self.knowledge:
                    raise RuntimeError("知识服务未配置")
                payload = self.knowledge.normalize_article(
                    {
                        **draft,
                        "question_id": f"FAQ-{key:06d}",
                        "source": {"name": "人工复核售后案例", "version": str(version)},
                    }
                )
                question_key = self._question_key(payload)
                state = "publishing"
            try:
                conn.execute(
                    """
                    UPDATE faq_candidates SET article=?,status=?,version=version+1,updated_by=?,
                        updated_at=datetime('now','localtime'),question_key=? WHERE id=?
                """,
                    (content, state, actor, question_key, key),
                )
            except sqlite3.IntegrityError as exc:
                raise FaqConflict("相同产品的标准问题已入库或正在发布，请检查重复内容") from exc
            if action != "publish":
                return self._public(
                    conn.execute("SELECT * FROM faq_candidates WHERE id=?", (key,)).fetchone()
                )
        # 文件和索引操作可能记录健康事件，不持有邮件库写锁。失败时保留已修改草稿以便重试。
        try:
            self._check_existing(question_key)
            saved = self.knowledge.save_article(payload)
        except FaqConflict:
            self._finish(key, "")
            raise
        except Exception as exc:
            self._finish(key, "")
            raise RuntimeError("知识发布失败，草稿已保留，请刷新后检查知识索引") from exc
        return self._finish(key, saved["filename"])

    def _finish(self, key, filename):
        """释放问题占位，仅在索引成功后记录文件名。已删原件不能因失败而恢复为待审核。"""
        with self._connect(write=True) as conn:
            conn.execute(
                """
                UPDATE faq_candidates SET
                    status=CASE WHEN ?<>'' THEN 'published' WHEN message_id IS NULL THEN 'rejected' ELSE 'pending' END,
                    filename=?,updated_at=datetime('now','localtime'),question_key=NULL
                WHERE id=? AND status='publishing'
            """,
                (filename, filename, key),
            )
            return self._public(
                conn.execute("SELECT * FROM faq_candidates WHERE id=?", (key,)).fetchone()
            )
