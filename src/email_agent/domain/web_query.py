"""只用公开的网络技术词、交换机型号和版本号构造外部检索词。"""

import re
import unicodedata

# 先移除可能含有型号样式的私有字段，防止把设备编号 GS108 当作产品型号。
_PRIVATE = re.compile(
    r"(?:https?://|www\.)[^\s，。；]+|[\w.+-]{1,128}@[\w.-]+|"
    r"(?:\b(?:s/?n|(?:serial|order)(?:[ _-]?(?:number|no|id))?|"
    r"(?:device|user|customer|ticket|case)[ _-]?id|api[ _-]?key|token|password|secret|ssid)\b\.?|"
    r"序列号|设备\s*(?:编号|号|ID)|订单(?:编号|号)?|工单(?:编号|号)?|客户编号|密码|密钥)"
    r"\s*(?:is\b|为)?\s*[:#=-]?\s*[\w./+-]+",
    re.IGNORECASE | re.ASCII,
)

# 产品系列只匹配完整且长度受限的型号，避免截取长序列号的前几位。
_PUBLIC = re.compile(
    r"交换机|路由器|网关|网管|端口|网口|光口|电口|光模块|网线|以太网|千兆|百兆|万兆|"
    r"离线|掉线|断网|断连|丢包|延迟|无法连接|连接失败|无法上网|不通|断开|不稳定|"
    r"网络|连接|故障|超时|闪烁|指示灯|不亮|亮灯|绑定|登录|添加设备|云管理|"
    r"供电|功率|电压|带宽|速率|参数|兼容性|配置|安装|设置|环路|聚合|固件版本|版本号|"
    r"(?<![\w@./-])(?:"
    r"(?P<model>(?:E-|HY-)?(?:G?PS|IPS|GFS?|GS|G?POE|P|SG|TL-SG|DGS|SW|X)-?\d{2,4}[A-Z]{0,2})|"
    r"(?P<version>V\d{1,2}(?:\.\d{1,3}){1,3})|"
    r"(?P<standard>poe\+{0,2}|vlan|dhcp|dns|stp|rstp|lacp|lldp|sfp\+?|rj45|tcp|udp|"
    r"igmp|snmp|qos|ipv[46]|wifi|wi-fi|802\.(?:3(?:af|at|bt)|1q))|"
    r"switch(?:es)?|router|gateway|ethernet|uplink|network|internet|wireless|cable|"
    r"port[s]?|fiber|fibre|speed|bandwidth|duplex|negotiation|managed|unmanaged|"
    r"offline|disconnect(?:ed|ing|ion)?|cannot connect|connect(?:ed|ion|ivity|ing)?|"
    r"no link|link|packet loss|latency|intermittent|slow|timeout|error|fail(?:ed|ure)?|"
    r"troubleshooting|blinking|indicator|led|cloud|binding|login|configuration|setup|"
    r"power|budget|voltage|watts?|compatibility|firmware|version"
    r")(?![\w@/-]|\.\w)",
    re.IGNORECASE | re.ASCII,
)


def public_search_text(*fields: str) -> str:
    """逐字段提取可外发的词并按首次出现去重，过滤后为空时交由调用方跳过。"""
    terms = {}
    for field in fields:
        text = unicodedata.normalize("NFKC", field or "")
        for match in _PUBLIC.finditer(_PRIVATE.sub(" ", text)):
            word = match.group()
            key = word.casefold()
            terms[key] = word.upper() if match.lastgroup else key
            if len(terms) == 32:
                return " ".join(terms.values())
    return " ".join(terms.values())
