"""以固定技术标签和双语步骤归纳 FAQ，不向外部服务提交案例，也不复制任何原文。"""

import re
import unicodedata

from email_agent.application.case_search import case_topics, clean_case_text, has_sensitive_content
from email_agent.application.knowledge_service import KnowledgeService
from email_agent.domain.product_apps import SWITCH_APP, identify_app
from email_agent.domain.support_types import normalize_intent

# 每项分别是适用应用、命中条件、中英文核对步骤。只有通用步骤可跨产品线使用。
_CHECKS = (
    (
        SWITCH_APP,
        r"power budget|功率预算|供电预算",
        "核对交换机的可用供电预算和终端总功耗。",
        "Check the switch's available power budget against the total power required by the connected devices.",
    ),
    (
        None,
        r"(?:check|replace|try|test).{0,32}cable|(?:检查|替换|更换|测试).{0,8}网线",
        "用已知正常的网线交叉测试。",
        "Test the connection with a known-good Ethernet cable.",
    ),
    (
        SWITCH_APP,
        r"(?:try|test|use).{0,12}(?:another|different) port|换端口|更换端口",
        "换用配置一致的正常端口交叉测试。",
        "Test with a working port that has the same configuration.",
    ),
    (
        SWITCH_APP,
        r"(?:check|verify).{0,32}vlan|(?:检查|核对|确认).{0,10}VLAN",
        "核对两端端口的 VLAN 成员关系及标签设置。",
        "Verify VLAN membership and tagging on both ends of the link.",
    ),
    (
        SWITCH_APP,
        r"(?:check|verify).{0,32}(?:LED|indicator)|(?:检查|查看|确认).{0,8}指示灯",
        "检查设备和端口的指示灯状态。",
        "Check the device and port indicators.",
    ),
    (
        SWITCH_APP,
        r"(?:check|verify).{0,32}(?:negotiation|duplex)|(?:检查|核对|确认).{0,10}(?:自协商|双工)",
        "核对链路两端的自协商和双工设置。",
        "Verify the negotiation and duplex settings at both ends of the link.",
    ),
    (
        None,
        r"(?:check|verify).{0,32}firmware version|(?:检查|核对|确认).{0,8}固件版本",
        "核实设备的硬件和固件版本。",
        "Check the device's hardware and firmware versions.",
    ),
)
# 额外拦截疑似密钥、工单标识和可改变知识文档结构的标记。
_UNSAFE = re.compile(
    r"@|[<>\x00-\x09\x0b-\x1f]|(?:^|\n)\s*(?:#|---)|"
    r"(?:连接地址|客户姓名|内部备注|订单号|工单号|客户名称|收件人|身份证)|"
    r"(?:ticket|order|customer)\s*(?:id|no\.?|number|name|#)\b|"
    r"(?:api[_-]?key|secret|token|password|passwd|用户名|口令|密码|序列号)\s*[:=：]|"
    r"\b(?:sn|id)[-_]?[a-z0-9]{6,}\b|(?:sk|ghp)[-_][a-z0-9]{10,}",
    re.IGNORECASE | re.ASCII,
)
# 允许复核员编辑的单行字段及长度上限；来源和问题编号始终由后台生成。
_FIELDS = {
    "title": 80,  # 文件标题。
    "category": 24,  # 结构化知识分类。
    "product_type": 80,  # 适用产品类型。
    "standard_question": 500,  # 中文问题。
    "keywords": 300,  # 检索关键词。
    "risk": 300,  # 操作风险提示。
    "english_reply": 4000,  # 经过人工复核的英文回复参考，可分段。
}


def extract_article(problem: str, solution: str, intent: str) -> dict:
    """仅输出受控标签、诊断建议和已知分类，未匹配的字段留空供人工补写。"""
    issue = clean_case_text(problem)
    answer = clean_case_text(solution)
    topics = [label for label in case_topics(issue) if label != "保修"][:3]
    # 同时核对本轮问题与最终处理结果。应用归属有疑问时留空，待审核员确认。
    app = identify_app(f"{issue}\n{answer}")
    if not app.relevant and not app.target:
        # 只讨论硬件时，答复可能提到为摄像头供电的上游交换机，以原问题的设备为准。
        app = identify_app(issue)
    product = app.device if not app.needs_confirmation else ""
    if not app.relevant and not product and topics:
        # 没有应用或设备线索的旧交换机案例仍沿用原有提取方式。
        product = "交换机"
    checks = [
        (step, reply)
        for required_app, pattern, step, reply in _CHECKS
        if not app.needs_confirmation
        and required_app in (None, app.target or SWITCH_APP)
        and re.search(pattern, answer, re.I | re.ASCII)
    ]
    category = normalize_intent(intent)
    title = "、".join(topics)
    return {
        "title": title,
        "category": category if category in KnowledgeService.ARTICLE_CATEGORIES else "故障排查",
        "product_type": product,  # 仅使用受控设备名，不保留客户原文
        "standard_question": f"如何排查{product}的{title}问题？" if topics and product else "",
        "keywords": "，".join(topics),
        "risk": "先核实适用型号和业务影响，可能中断网络的操作应安排在维护窗口。",
        "general_steps": [step for step, _ in checks],
        "english_reply": " ".join(reply for _, reply in checks),
    }


def _checked_text(text, limit, *, multiline=False):
    """限制编辑长度、换行和敏感数据，错误提示避免回显用户输入。"""
    if not isinstance(text, str) or len(text) > limit or (not multiline and "\n" in text):
        raise ValueError("字段类型、换行或长度不符合要求")
    value = unicodedata.normalize("NFKC", text)
    if has_sensitive_content(value) or _UNSAFE.search(value):
        raise ValueError("请移除联系方式、地址、密钥、内部编号或文档标记")
    return text.strip()


def validate_article(article):
    """只接收允许人工编辑的字段，未填完整时允许保存草稿。"""
    if not isinstance(article, dict) or article.keys() != _FIELDS.keys() | {"general_steps"}:
        raise ValueError("候选知识字段不完整或包含未允许的字段")
    steps = article["general_steps"]
    if not isinstance(steps, list) or len(steps) > 20:
        raise ValueError("处理步骤应为列表，最多填写 20 项")
    result = {
        key: _checked_text(article[key], limit, multiline=key == "english_reply")
        for key, limit in _FIELDS.items()
    }
    result["general_steps"] = [text for step in steps if (text := _checked_text(step, 500))]
    if result["category"] not in KnowledgeService.ARTICLE_CATEGORIES:
        raise ValueError("请选择有效的知识分类")
    return result
