"""案例检索与回复复核共用的型号和版本识别规则。"""

import re

# 仅识别支持的型号前缀及数字格式，降低普通数字误匹配的概率。
MODEL_TOKEN = re.compile(
    r"(?<![a-z0-9-])(?:e-|hy-)?(?:g?ps|ips|gfs?|gs|g?poe|p|sg|tl-sg|dgs|sw-spd|cam-conn|sw|x)"
    r"-?\d{2,4}[a-z]{0,2}(?![a-z0-9-])",
    re.IGNORECASE | re.ASCII,
)

# 版本类型和编号须同时匹配；没有类别的 V2.0 不可当成明确的硬件或固件版本。
VERSION_TOKEN = re.compile(
    r"(?<![a-z])(?:(?:(?P<hw>硬件|hardware|h/?w|rev(?:ision)?)|(?P<fw>固件|firmware|f/?w))"
    r"[\s.:_-]*(?:版本号?|version|rev(?:ision)?|ver)?[\s.:_-]*v?|(?:版本号?|version|ver\.?|v))"
    # 同时识别 6.71、A1 和 Rev.B，避免将英文比较词 vs 当作版本。
    r"[\s.:_-]*(?P<number>[a-z]?\d{1,8}(?:[._-]\d{1,8})*[a-z0-9]*|(?<!v)[a-z])(?![a-z0-9])",
    re.IGNORECASE | re.ASCII,
)


def product_models(text: str) -> set[str]:
    """提取型号，忽略大小写和连字符差异。"""
    return {m.replace("-", "").lower() for m in MODEL_TOKEN.findall(text)}


def version_mentions(text: str) -> set[tuple[str, str]]:
    """按硬件、固件与未指明类型分别记录版本，保留同类多版本供冲突判断。"""
    return {
        ("hw" if match["hw"] else "fw" if match["fw"] else "unknown", match["number"].lower())
        for match in VERSION_TOKEN.finditer(text)
    }
