"""海外应用与设备的对应关系。客户安装的应用和设备应使用的应用分别记录。"""

import re
import unicodedata
from dataclasses import dataclass

from email_agent.domain.mail_routing import current_request_body
from email_agent.domain.product_identifiers import product_models

CAMERA_APP = "Amitres"  # 摄像头应用，名称不含 IOT 后缀
SWITCH_APP = "Amitres IOT"  # 交换机应用，IOT 是产品名的一部分
APP_POLICY = (
    "Amitres IOT 是交换机应用，Amitres 是摄像头应用。两款应用不同，IOT 不可省略。"
    "保留客户实际提到的应用名，不能据此断言设备类型或功能。设备与应用不符时指出对应关系，"
    "两类设备并存或信息不足时先确认目标设备和型号。不要将一种应用的操作步骤套用到另一种。"
    "此对应关系不表示任一型号都支持云管理。"
)

# 先消费完整后缀，仅限制英文标识边界，中文可直接跟在名称前后。
_NAME = re.compile(r"(?<![a-z0-9_])amitres(?P<iot>[\s_-]*iot)?(?![a-z0-9_])", re.I | re.ASCII)
# 链接和邮箱不能用于判定设备，也不能在规范名称时破坏其地址。
_ADDRESS = re.compile(r"(?:https?://|www\.)\S+|\S+@\S+", re.I)
_CAMERA = re.compile(
    r"摄像头|摄像机|网络相机|\b(?:cameras?|ipcams?|webcams?|ipc)\b", re.I | re.ASCII
)
# 排除常用的动词结构，例如 switch to the camera app。
_SWITCH = re.compile(
    r"交换机|云网管|\bswitches\b|\b(?:my|the|this|our|your|a|network|ethernet|poe|managed|unmanaged|gigabit)\s+switch\b"
    r"|\bswitch\b(?!\s+(?:to|from|on|off|between|back|over|accounts?|apps?)\b)",
    re.I | re.ASCII,
)
_APP_TERM = re.compile(
    r"\b(?:apps?|application|applet|mini[ -]?program)\b|小程序|应用程序|手机应用|手机端|客户端",
    re.I | re.ASCII,
)
# 仅明确询问应用归属时，允许在没有其他技术依据的情况下回答名称。
_CHOICE = re.compile(
    r"\b(?:which|what)\s+(?:(?:mobile|android|ios|management|phone)\s+)?(?:app|application)\b"
    r"|(?:哪个|什么|哪款|哪一个|哪种).{0,8}(?:app|应用|客户端|软件)|(?:app|应用|客户端)(?:叫|是)(?:什么|哪个)",
    re.I | re.ASCII,
)


def mentioned_apps(text: str) -> tuple[str, ...]:
    """提取客户实际提及的应用，保持先后顺序并合并大小写等拼写差异。"""
    cleaned = _ADDRESS.sub(" ", unicodedata.normalize("NFKC", text))
    return tuple(
        dict.fromkeys(SWITCH_APP if m["iot"] else CAMERA_APP for m in _NAME.finditer(cleaned))
    )


def canonical_app_names(text: str, *, original: tuple[str, ...] = ()) -> str:
    """规范应用名称并跳过网址和邮箱。仅翻译来信时按原文恢复被模型改错的唯一名称。"""

    def canonical(match: re.Match) -> str:
        """地址按原文输出，应用按完整后缀选择正式名称。"""
        if match["address"]:
            return match.group()
        if len(original) == 1:
            return original[0]
        return SWITCH_APP if match["iot"] else CAMERA_APP

    return re.sub(
        rf"(?P<address>{_ADDRESS.pattern})|{_NAME.pattern}", canonical, text, flags=re.I | re.ASCII
    )


def _devices(text: str) -> set[str]:
    """只把设备名与已知交换机型号当作硬件线索，PoE 和 Wi-Fi 本身不足以区分设备。"""
    devices = set()
    if _CAMERA.search(text):
        devices.add(CAMERA_APP)
    if _SWITCH.search(text) or any(
        model.startswith(("gs", "gf", "gps", "gpoe", "poe", "ips", "hypoe"))
        for model in product_models(text)
    ):
        devices.add(SWITCH_APP)
    return devices


@dataclass(frozen=True)
class AppContext:
    """本轮来信的产品判断，供意图、检索、起草及复核共用。"""

    target: str  # 设备应使用的应用，未能判断或涉及两类设备时留空
    mentioned: tuple[str, ...]  # 客户实际使用或询问的名称，可能与目标设备不符
    relevant: bool  # 本轮是否明确提到应用或客户端
    asks_choice: bool  # 是否明确询问使用哪款应用

    @property
    def needs_confirmation(self) -> bool:
        """信息不足、两款应用并存或客户所用应用与设备不符时须人工复核。"""
        return self.relevant and (
            not self.target or any(name != self.target for name in self.mentioned)
        )

    @property
    def device(self) -> str:
        """给出检索所用的中文设备类别，不将未知设备默认归到任何一类。"""
        return {SWITCH_APP: "交换机", CAMERA_APP: "摄像头"}.get(self.target, "")

    def instruction(self) -> str:
        """只提供受控的产品映射和本轮范围，不从历史、译文或生成稿推断设备。"""
        target = (
            f"{self.device}，对应应用 {self.target}" if self.target else "尚无法唯一确定，请勿猜测"
        )
        names = "、".join(self.mentioned) or "未提及"
        return f"{APP_POLICY}\n本轮产品线索：{target}。客户提及的应用：{names}。"

    def keywords(self, words: list[str]) -> list[str]:
        """剔除模型虚构的应用关键词，分别保留客户原名和硬件对应的正式名称。"""
        clean = [w for w in words if not mentioned_apps(w)]
        if self.relevant:
            clean.extend(self.mentioned)
            if self.target:
                clean.extend((self.target, self.device))
        return list(dict.fromkeys(clean))

    def requires_clarification(self, draft: str) -> bool:
        """对照原文检查模型推荐的应用及归属，未提到应用的普通回复不受影响。"""
        if self.needs_confirmation:
            return True
        names = mentioned_apps(draft)
        if not names:
            return self.asks_choice
        if any(name != self.target for name in names):
            return True
        # 即使应用名称写对，也不能把对应的设备类别写反。
        devices = _devices(_ADDRESS.sub(" ", draft))
        return bool(devices and self.target not in devices)

    def clarification(self) -> str:
        """错误应用下的操作步骤不可换名沿用，只给出已确定的名称和必要的追问。"""
        if len(self.mentioned) > 1:
            comparison = "Amitres IOT is for switches, and Amitres is for cameras."
            if self.target:
                return f"{comparison} For your device, the relevant app is {self.target}."
            return comparison + " Which device and model are you trying to manage?"
        if self.target:
            mapping = (
                "For switches that support app management, use Amitres IOT."
                if self.target == SWITCH_APP
                else "For cameras, use Amitres."
            )
            if self.asks_choice:
                return mapping
            return (
                mapping
                + " Could you confirm the app name on your phone and share the exact error message?"
            )
        return "Could you confirm whether you are using a switch or a camera and share the exact model?"


def identify_app(text: str) -> AppContext:
    """优先按本轮明确的设备类型判断。只有未说明设备时才用唯一的应用名判断。"""
    current = _ADDRESS.sub(" ", unicodedata.normalize("NFKC", current_request_body(text)))
    names = mentioned_apps(current)
    devices = _devices(current)
    choices = devices or set(names)
    target = next(iter(choices)) if len(choices) == 1 else ""
    choice = bool(_CHOICE.search(current))
    return AppContext(target, names, bool(names or choice or _APP_TERM.search(current)), choice)


def matches_app_source(target: str, source: str, section: str, content: str) -> bool:
    """过滤另一产品线的资料，保留共用资料。文件和章节优先于描述中的配套设备。"""
    if not target:
        return True
    heading = f"{source} {section}"
    devices = _devices(heading)
    devices.update(mentioned_apps(heading))
    if re.search(r"\bCAM-", heading, re.I | re.ASCII):
        devices.add(CAMERA_APP)
    if re.search(r"\bSW-", heading, re.I | re.ASCII):
        devices.add(SWITCH_APP)
    if devices and target not in devices:
        return False
    names = mentioned_apps(content)
    if names and target not in names:
        return False
    if not devices:
        devices = _devices(content)
    return not devices or target in devices
