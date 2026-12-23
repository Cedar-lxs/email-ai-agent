"""工作台检索和统计共享的售后类型，沿用邮件处理时的分类。"""

# 技术售后类别，供筛选和统计共用。
TECHNICAL_TYPES = (
    "故障排查",
    "安装配置",
    "网络连接",
    "软件固件",
    "使用指导",
    "其他技术问题",
    "兼容性问题",
    "技术参数咨询",
)
SUPPORT_TYPES = (*TECHNICAL_TYPES, "业务问题", "其他", "未分类")  # 报表的完整分类，包含非技术诉求和未能分类的来信。


def normalize_intent(value: object) -> str:
    """兼容旧标签，未知文本不直接作为报表维度，也不推断它属于某个技术类别。"""
    label = value.strip() if isinstance(value, str) else ""
    if label == "故障":
        return "故障排查"
    return label if label in SUPPORT_TYPES else "未分类"
