"""在已回复或已结案的本地案例中检索。只供工作台参考，不接入起草及投递流程。"""

import html
import re
import sqlite3
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from email_agent.domain.support_types import SUPPORT_TYPES, normalize_intent

# 问候、签名、转发和引用部分不参与匹配。遇到口令字段舍弃该行后续内容，
# 避免在预览和索引词中留下值。自由文本姓名无法仅凭格式可靠识别。
_END = re.compile(
    r"^(?:>|-{2,}|_{4,}|On .{1,500} wrote:|在.{1,500}写道|发件人:|原始邮件|"
    r"From:|Begin forwarded message|Sent from |Kind regards|Best regards|Best wishes|"
    r"Regards\b|Sincerely\b|Technical Support\b|Thanks(?: and regards)?(?:[,!.]|$)|此致|敬礼)",
    re.IGNORECASE,
)
# 行首称呼可能含姓名，提取问题前先移除。
_GREETING = re.compile(
    r"^(?:(?:dear|hello|hi|hey)\b|尊敬的|您好|你好)[^,，!\n。]{0,60}(?:[,，!。]|$)\s*",
    re.IGNORECASE,
)
# 疑似敏感字段的起始位置，字段的值也应从预览中去掉。
_SECRET = re.compile(
    r"\b(?:password|passwd|passphrase|pwd|api[ _-]?key|(?:access[ _-]?)?token|secret|"
    r"authorization|bearer|credential[s]?|s/?n|serial(?: number)?|ssid|username|user id|"
    r"verification code|private[ _-]?key|security code|activation code|otp|passcode|"
    r"device[ _-]?id|contact|whatsapp|fax|tel|telephone|phone|mobile|address|wechat)\b|"
    r"密码|口令|密钥|令牌|验证码|用户名|账号|序列号|设备编号|微信|电话|手机|联系方式|收件地址",
    re.IGNORECASE | re.ASCII,
)
# 过滤网址、邮箱、电话、网络地址及疑似长标识符。
_CONTACT = re.compile(
    r"(?:https?://|www\.)\S+|\S{1,160}@\S+|"
    r"\b(?:[\da-f]{2}[:-]){5}[\da-f]{2}\b|\b(?:\d{1,3}\.){3}\d{1,3}\b|"
    r"(?<!\w)(?:[\da-f]{0,4}:){3,7}[\da-f]{0,4}\b|"
    r"\+?\d(?:[() .-]*\d){6,}|[a-z0-9_=-]{32,}",
    re.IGNORECASE | re.ASCII,
)
# 仅识别支持的型号前缀及数字格式，降低普通数字误匹配的概率。
_MODEL = re.compile(
    r"(?<![a-z0-9-])(?:e-|hy-)?(?:g?ps|ips|gfs?|gs|g?poe|p|sg|tl-sg|dgs|sw-spd|cam-conn|sw|x)"
    r"-?\d{2,4}[a-z]{0,2}(?![a-z0-9-])",
    re.IGNORECASE | re.ASCII,
)

# 只把固定的技术主题名写入匹配原因，客户原文、姓名等不作为标签返回。
_TOPICS = {
    label: re.compile(pattern, re.IGNORECASE | re.ASCII)
    for label, pattern in {
        "PoE 供电": r"\bpoe\b|power over ethernet|802\.3(?:af|at|bt)|以太网供电",
        "供电异常": r"不供电|无法供电|供电不足|无法开机|不通电|no power|not (?:powering|receiving power)|power failure",
        "供电预算": r"供电预算|功率预算|功率不足|power budget|wattage",
        "VLAN": r"\bvlan[s]?\b|虚拟局域网|802\.1q",
        "端口隔离": r"端口隔离|端口分离|\bport[- ]isolat|\bisolated ports?\b",
        "设备登录": r"登[录陆]|管理界面|管理页面|\blog[ -]?(?:in|on)\b|\bsign in\b|\bweb (?:gui|interface)\b",
        "保修": r"保修|质保|\bwarrant(?:y|ies)\b",
        "端口镜像": r"端口镜像|\bport[- ]mirror|\bmirror(?:ing|ed)? port",
        "丢包": r"丢包|packet loss|dropped packets?|losing packets?",
        "网络断连": r"掉线|离线|断网|断连|频繁断开|无法连接|不通|offline|disconnect|no link|link down|link flap|cannot connect",
        "链路速率": r"千兆|百兆|速率|协商|带宽|speed|negotiation|bandwidth|mbps|gbps",
        "光模块": r"\bsfp\b|光模块|光纤|光口|fi(?:ber|bre)|transceiver",
        "环路保护": r"\b(?:stp|rstp|mstp|loop)\b|生成树|环路",
        "链路聚合": r"\blacp\b|链路聚合|link aggregation",
        "固件": r"\bfirmware\b|固件|刷机",
        "设备绑定": r"绑定|添加设备|\bbind(?:ing)?\b|add device",
        "指示灯": r"指示灯|闪烁|\bleds?\b|blink",
        "地址分配": r"\bdhcp\b|地址分配|获取不到IP",
        "组播": r"\bigmp\b|组播|multicast",
        "复位": r"\breset\b|恢复出厂|复位|重置",
    }.items()
}
# 这些通用表达无法有效区分故障，分词后排除。
_STOP_WORDS = """
and are the you your our for with not working from switch switches network device devices
have has can how what this that why there when which please could need help support
issue problem does will just about thank thanks camera cameras
question questions regarding kindly inquiry sincerely regards assistance hello dear mail email
交换 换机 设备 网络 如何 请问 请帮 问题 无法 需要 什么 可以 不能 我们 你们 这个 没有 一个 出现
"""
_STOP = frozenset(_STOP_WORDS.split())


def _clean(raw):
    """规范化邮件文本，剔除引用、签名及可识别的联系方式和敏感字段。"""
    text = unicodedata.normalize("NFKC", html.unescape(raw or ""))
    text = re.split(r"<blockquote\b", text, maxsplit=1, flags=re.IGNORECASE)[0]
    text = re.sub(r"<(?:br|/p|/div)\s*/?>", "\n", text, flags=re.IGNORECASE)
    parts = []
    for line in re.sub(r"<[^<>\n]{1,512}>", " ", text).splitlines():
        line = line.strip()
        if _END.match(line):
            break
        line = _GREETING.sub("", line)
        private = _SECRET.search(line)
        if private:
            suffix = line[private.end() :].strip(" :=：为")
            line = line[: private.start()]
        line = _CONTACT.sub(" ", line)
        if line.strip():
            parts.append(line)
        if private and not suffix:
            # 字段名单独一行时，值可能跨越多行，截断后续内容。
            break
    return " ".join(" ".join(parts).split())


def _short(text, limit):
    """按字符数截取预览，超出上限时为省略号预留一位。"""
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _models(text):
    """提取型号，忽略大小写和连字符差异。"""
    return {m.replace("-", "").lower() for m in _MODEL.findall(text)}


@dataclass
class _Features:
    """用于比较两封来信的型号、技术主题和词项集合。"""

    # 归一化后的设备型号，用于排除明显冲突的案例。
    models: set[str]
    # 从预设技术主题中识别出的标签，可直接用于解释匹配原因。
    topics: set[str]
    # 去掉型号及停用词后的英文单词和相邻汉字对。
    terms: set[str]

    @classmethod
    def parse(cls, text):
        """将问题文本拆成三组独立特征，避免同一型号重复贡献词项分数。"""
        value = _MODEL.sub(" ", text.lower())
        terms = set(re.findall(r"[a-z]{3,}", value))
        for seq in re.findall(r"[\u4e00-\u9fff]{2,}", value):
            terms.update(seq[i : i + 2] for i in range(len(seq) - 1))
        topics = {label for label, pattern in _TOPICS.items() if pattern.search(value)}
        return cls(_models(text), topics, terms - _STOP)

    def match(self, other, *, explicit):
        """返回匹配分和理由，显式搜索时强制匹配查询指定的型号。"""
        # 指定型号搜索只匹配该型号。源邮件仍可参考没有限定型号的通用案例。
        same_model = bool(self.models & other.models)
        if self.models and not same_model and (explicit or other.models):
            return 0, []
        topics = self.topics & other.topics
        words = self.terms & other.terms
        if self.topics and not topics:
            return 0, []
        if not self.topics:
            if not words and not (same_model and not self.terms):
                return 0, []
            if not same_model and len(self.terms) > 2 and len(words) < 2:
                return 0, []
        reasons = []
        score = 0
        if same_model:
            score += 30
            reasons.append("型号一致")
        if topics:
            score += 30 + round(20 * len(topics) / len(self.topics))
            reasons.append("相同主题 · " + "、".join(sorted(topics)[:3]))
        if words:
            score += round(15 * len(words) / len(self.terms))
            reasons.append("问题关键词重合")
        return max(1, score), reasons


def _threads(conn, ledger):
    """根据邮件引用关系和已接受的投递记录构造会话分组查询函数。"""
    # 客户可回复上一封来信，也可引用实际投递的 SMTP Message-ID。
    # 用同一个连通分组处理多轮追问、兄弟回复及异常循环引用。
    parents = {}

    def group(value):
        """沿引用链找到所属会话的代表标识，并缩短后续查找路径。"""
        key = (value or "").strip().strip("<>")
        while key in parents:
            parents[key] = parents.get(parents[key], parents[key])
            key = parents[key]
        return key

    sql = "SELECT message_id,in_reply_to FROM processed_emails WHERE in_reply_to<>''"
    if ledger:
        sql += """ UNION ALL SELECT business_message_id,email_message_id
                   FROM outbound_deliveries WHERE status='accepted'"""
    for key, ref in conn.execute(sql):
        a, b = group(key), group(ref)
        if a and b and a != b:
            parents[a] = b
    return group


def _candidates(conn, tables):
    """合并已回复邮件和人工结案记录，排除本方邮箱发出的邮件。"""
    # 旧会话可能含有尚未发送的草稿。只有明确回复时间、同一客户且正文唯一时，
    # 才可在没有投递记录时采用。已有失败或待确认记录时不能使用旧会话。
    base = "SELECT p.message_id,p.subject,p.original_body,p.intent,"
    queries = []
    legacy = """
        'replied',p.replied_at,h.content
        FROM processed_emails p JOIN conversation_history h
          ON p.message_id=h.message_id AND lower(p.sender)=lower(h.sender_email)
        WHERE p.status='replied' AND p.replied_at<>'' AND h.role='agent'
    """
    if "outbound_deliveries" in tables:
        queries.append(
            base
            + """
            'replied',COALESCE(d.completed_at,p.replied_at,d.created_at),d.body
            FROM processed_emails p JOIN outbound_deliveries d ON d.business_message_id=p.message_id
            WHERE p.status='replied' AND d.status='accepted' AND lower(p.sender)=lower(d.recipient)
        """
        )
        legacy += " AND NOT EXISTS (SELECT 1 FROM outbound_deliveries d WHERE d.business_message_id=p.message_id)"
    queries.append(base + legacy + " GROUP BY p.message_id HAVING COUNT(DISTINCT h.content)=1")
    if {"manual_tickets", "manual_ticket_history"} <= tables:
        queries.append(
            base
            + """
            'resolved',t.resolved_at,h.note
            FROM processed_emails p JOIN manual_tickets t ON t.message_id=p.message_id
            JOIN manual_ticket_history h ON h.message_id=p.message_id
            WHERE p.status='escalated' AND t.status='resolved' AND h.action='resolve'
              AND h.version=(SELECT MAX(x.version) FROM manual_ticket_history x
                             WHERE x.message_id=t.message_id AND x.action='resolve')
        """
        )
    accounts = "SELECT lower(trim(value)) FROM app_settings WHERE key='mailbox_owner'"
    if "mail_jobs" in tables:
        accounts += " UNION SELECT lower(trim(account)) FROM mail_jobs"
    # SQL 片段均来自上方固定模板。用户搜索内容不拼接进查询。
    sql = " UNION ALL ".join(queries)
    return conn.execute(
        f"""
        WITH available(message_id,subject,problem,intent,source,closed_at,solution) AS ({sql})
        SELECT a.* FROM available a JOIN processed_emails p ON p.message_id=a.message_id
        WHERE trim(p.sender)<>'' AND lower(trim(p.sender)) NOT IN ({accounts})
        ORDER BY a.closed_at DESC,a.message_id
        """
    )


class CaseSearch:
    """为工作台检索可供人工参考的历史解决方案。"""

    def __init__(self, db):
        """固定数据库路径，查询时单独建立只读连接。"""
        # 当前邮件库的绝对路径，供 SQLite 只读 URI 使用。
        self.path = Path(db.db_path).resolve()

    def search(self, *, message_id="", query="", limit=5, intent=""):
        """在同一个只读快照内按来信或关键词检索，最多返回 20 条案例。"""
        if not isinstance(message_id, str) or len(message_id) > 4096:
            raise ValueError("邮件标识无效")
        if not isinstance(query, str) or len(query) > 200:
            raise ValueError("搜索词不能超过 200 个字符")
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("每次最多显示 20 条案例")
        if not isinstance(intent, str) or (
            intent and intent not in SUPPORT_TYPES and intent != "故障"
        ):
            raise ValueError("无效的售后类型")
        query = query.strip()
        with closing(
            sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=10)
        ) as conn:
            conn.execute("BEGIN")
            current = None
            if message_id:
                current = conn.execute(
                    "SELECT subject,original_body,intent FROM processed_emails WHERE message_id=?",
                    (message_id,),
                ).fetchone()
                if current is None:
                    raise LookupError("找不到原邮件")
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            group = _threads(conn, "outbound_deliveries" in tables)
            candidates = _candidates(conn, tables)
            return self._rank(
                candidates,
                group,
                message_id,
                current,
                query,
                normalize_intent(intent) if intent else "",
                limit,
            )

    @staticmethod
    def _rank(candidates, group, message_id, current, query, intent, limit):
        """排除同一会话及型号冲突，按相关性排序去重后返回案例及候选数量。"""
        subject, body, label = current or ("", "", "")
        source_text = _clean(subject) + " " + _clean(body)
        source = _Features.parse(source_text)
        extra = _Features.parse(_clean(query))
        requested = source.models | extra.models
        conflicting_query = bool(source.models and extra.models - source.models)
        source_group = group(message_id)
        results = []
        size = 0
        for key, title, raw, kind, origin, closed_at, answer in candidates:
            kind = normalize_intent(kind)
            thread = group(key)
            if thread == source_group or (intent and kind != intent):
                continue
            title, problem, solution = _clean(title), _clean(raw), _clean(answer)
            text = title + " " + problem
            if (
                not solution
                or not text.strip()
                or (current and text.casefold() == source_text.casefold())
            ):
                continue
            size += 1
            if conflicting_query or (not current and not query):
                continue
            case = _Features.parse(text)
            # 回复正文只用于复核型号冲突，不因解决方案中的常见术语而扩大命中。
            answer_models = _models(solution)
            if case.models and answer_models - case.models:
                continue
            if requested and (case.models | answer_models) - requested:
                continue
            score, reasons = source.match(case, explicit=False)
            if query:
                boost, matched = extra.match(case, explicit=True)
                if not boost:
                    continue
                score = boost + round(score * 0.35)
                reasons = list(dict.fromkeys(matched + reasons))
            if score <= 0:
                continue
            if kind != "未分类" and kind == normalize_intent(label):
                score += 5
                reasons.append("售后类型一致")
            case_data = {
                "message_id": key,
                "subject": _short(title, 120),
                "intent": kind,
                "closed_at": closed_at,
                "source": origin,
                "score": min(score, 100),
                "reasons": reasons,
                "problem": _short(problem or title, 200),
                "solution": _short(solution, 280),
            }
            results.append((thread, (text.casefold(), solution.casefold()), case_data))
        # 同分时保留较新的回复；同一会话或复制的案例只展示最相关的一条。
        results.sort(key=lambda x: x[2]["score"], reverse=True)
        seen_threads = set()
        seen_content = set()
        matches = []
        for thread, content, item in results:
            if thread not in seen_threads and content not in seen_content:
                seen_threads.add(thread)
                seen_content.add(content)
                matches.append(item)
        return {"cases": matches[:limit], "total": len(matches), "pool_size": size}
