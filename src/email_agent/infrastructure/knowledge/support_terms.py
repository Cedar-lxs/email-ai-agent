"""为交换机售后检索补充中英文同义词，保留客户原文及型号。"""

import re
import unicodedata


# 拦截明确的报价、费用和发票诉求，避免引用技术资料回答商务问题。
_BILLING = re.compile(
    r"报价|询价|单价|开票|发票|运费|批发价|采购价|价格是多少|多少钱|"
    r"\b(?:invoices?|quotations?|prices?|pricing|shipping (?:costs?|rates?|fees?)|"
    r"freight (?:costs?|rates?)|(?:send|provide|request|need|get) (?:a )?quote)\b",
    re.IGNORECASE | re.ASCII,
)


def is_billing_request(text: str) -> bool:
    """明确的计价或开票诉求不能凭产品型号引用技术参数来回答。"""
    return bool(_BILLING.search(unicodedata.normalize("NFKC", text)))


def _rule(english: str, chinese: str, terms: str) -> tuple[re.Pattern, list[str]]:
    """编译中英文匹配条件，同时整理命中后追加的检索词。"""
    # 用英文边界避开 support / transport 中的 port，同时允许中文紧邻缩写。
    pattern = rf"(?<![a-z0-9_])(?:{english})(?![a-z0-9_])|(?:{chinese})"
    return re.compile(pattern), terms.split()


# 每条规则把客户描述的中英文故障现象映射到补充检索词。
_RULES = (
    _rule(
        r"(?:cameras?|video|nvr|surveillance|streams?).{0,45}\b"
        r"(?:lag(?:s|ging)?|stutter(?:s|ing)?|freez(?:es?|ing)|delays?|choppy)",
        r"(?:摄像机|摄像头|监控|画面|视频).{0,15}(?:卡顿|卡住|延时|延迟|不流畅)",
        "摄像头画面卡顿 监控视频 延迟",
    ),
    _rule(
        r"no (?:link|port) (?:led|light)|(?:port|link|ethernet|rj45) (?:led|light)s?"
        r".{0,30}\b(?:never lights?|off|dark|not lit|won't light|unlit)",
        r"(?:端口|网口|接口).{0,6}灯(?:不亮|灭了)",
        "交换机端口指示灯不亮 网口不通",
    ),
    _rule(
        r"(?:never|can't|cannot|unable to|do not|doesn't|don't|not) (?:get|obtain|receive|acquire)"
        r" (?:an? )?(?:ip(?:v[46])?(?: address)?|dhcp lease|address)|no ip address",
        r"(?:拿不到|分配不到|无法获取|获取不到)\s*ip",
        "交换机获取不到IP地址 无法上网 DHCP",
    ),
    _rule(
        r"poe (?:socket|port)s?.{0,16}\b(?:won't|will not|fails? to|can't|doesn't|cannot)"
        r" (?:power|energi[sz]e|supply power)",
        r"poe\s*(?:端口|接口|口).{0,6}(?:没电|没有电)",
        "PoE不供电 交换机端口不供电 供电异常",
    ),
    _rule(
        r"(?:static|fixed|manual) (?:management )?(?:ip(?:v[46])?(?: address)?|address)",
        r"(?:固定|静态|手动设置)\s*ip",
        "固定IP地址 静态IP 网关 DNS",
    ),
    _rule(
        r"dhcp (?:snooping|inspection)", r"dhcp\s*(?:侦听|监听)",
        "DHCP侦听 DHCP Snooping",
    ),
    _rule(
        r"(?:(?:add|bind|register).{0,45}\bcloud (?:account|management|platform)|(?:scan|scanned|scanning) "
        r"(?:a |the )?qr code.{0,30}(?:switch|device|bind|add))",
        r"云平台.{0,15}(?:添加|绑定)|(?:扫码|二维码).{0,25}(?:云平台|绑定)|云网管绑定",
        "云网管 绑定设备 交换机云管理",
    ),
    _rule(
        r"(?<!not )offline(?! (?:installer|installation|mode|manual))|not online",
        r"(?<!非)离线(?!安装|模式)|不在线|云(?:端|平台|网管).{0,12}(?:找不到|看不到|无法发现).{0,8}(?:设备|交换机)",
        "设备离线 设备不在线 绑定离线 云管理离线",
    ),
    _rule(
        r"(?:add(?:ing)?|bind(?:ing)?|register(?:ing)?) "
        r"(?:(?:a|the|my|our|your|another|this) )?(?:new )?(?:devices?|switch(?:es)?)(?!-)",
        r"添加(?:设备|交换机)|(?<!解除)绑定设备|设备绑定",
        "添加设备 绑定设备 设备绑定",
    ),
    _rule(
        r"(?:unbind|unlink|unpair)(?:ing)? (?:the |my |a )?(?:devices?|switch(?:es)?)",
        r"解绑设备|设备解绑|解除绑定",
        "解绑设备 设备解绑 解除绑定",
    ),
    _rule(
        r"(?:ports?|link)(?: \d+)? (?:is |are |stays? |remains? )?"
        r"(?:down|not working|failure|dead|not coming (?:back )?up"
        r"|(?:won't|fails? to|does not|doesn't|cannot) (?:come (?:back )?up|recover))"
        r"|no (?:ethernet )?link|link (?:loss|lost|drops?|flapping)",
        r"(?:端口|网口|链路)(?:无反应|不通|故障|断开|不工作|无法恢复|掉线|不亮)",
        "端口无反应 端口不通 端口故障 指示灯",
    ),
    _rule(
        r"(?:poe|power over ethernet) (?:is )?(?:not working|failure|stopped powering"
        r"|not (?:supplying|delivering) power)|poe ports? (?:have |has )?no power"
        r"|no (?:poe(?: power)?|power over ethernet|power (?:from|on) (?:the )?poe)",
        r"(?:poe|端口|网口) ?(?:无法供电|不供电|供电异常)|poe故障",
        "PoE不供电 供电异常",
    ),
    _rule(
        r"(?:poe )?power budget|poe wattage",
        r"功率预算|供电功率|供电预算",
        "供电功率 功率预算",
    ),
    _rule(
        r"(?:won't|not|doesn't|can't|cannot) power on"
        r"|(?:^|(?:switch|unit|device) (?:has |gets )?)no power"
        r"(?! over ethernet| (?:from|on) (?:the )?poe)",
        r"无法开机|不能开机|不通电",
        "无法开机 不能开机 不通电 指示灯不亮 电源",
    ),
    _rule(
        r"no internet|(?:can't|cannot|unable to) connect(?! to (?:the )?(?:app|cloud|web))",
        r"无法上网|无网络|网络不通|无法访问互联网",
        "无法上网 无网络 连接失败 网络不通",
    ),
    _rule(
        r"vlans?|virtual (?:local area networks?|lans?)",
        r"虚拟局域网|划分vlan",
        "VLAN配置 VLAN划分 虚拟局域网",
    ),
    _rule(
        r"port isolation|isolate (?:the )?ports?",
        r"端口隔离|隔离端口",
        "端口隔离 port isolation",
    ),
    _rule(
        r"link aggregation|port aggregation|lacp",
        r"链路聚合|端口聚合",
        "链路聚合 端口聚合 link aggregation",
    ),
    _rule(
        r"loop (?:detection|prevention|protection)|network loops?",
        r"环路检测|环路保护|网络环路",
        "网络环路 环路检测 环路保护",
    ),
    _rule(
        r"(?:sfp\+?|optical|fib(?:er|re)) (?:transceivers?|modules?)",
        r"光模块|光纤模块",
        "光模块 SFP transceiver",
    ),
    _rule(
        r"auto[ -]?negotiation|link negotiation|(?:port|link) speed",
        r"(?:端口|自动|速率)协商|协商速率|端口速率",
        "端口速率 自动协商 协商速率",
    ),
    _rule(
        r"firmware (?:updates?|upgrades?)|(?:update|upgrade|updating|upgrading) "
        r"(?:(?:the|my|switch) )?firmware",
        r"升级固件|固件升级|更新固件",
        "固件升级 升级固件 firmware upgrade",
    ),
    _rule(
        r"factory[ -]reset|restore (?:the )?factory (?:settings|defaults?)",
        r"恢复出厂|重置出厂",
        "恢复出厂设置 factory reset",
    ),
    _rule(
        r"(?:forgot(?:ten)?|lost) (?:my |the )?(?:admin |login )?password",
        r"忘记(?:登录|管理)?密码|密码忘了",
        "忘记密码 登录密码",
    ),
)


def expand_support_query(text: str) -> str:
    """只匹配原始问题。重复描述、译文和多轮转发不应叠加同一术语的权重。"""
    value = unicodedata.normalize("NFKC", text).casefold().replace("’", "'")
    value = re.sub(r"[ \t]+", " ", value).strip()
    additions = []
    for pattern, terms in _RULES:
        if not pattern.search(value):
            continue
        additions.extend(t for t in terms if t.casefold() not in value and t not in additions)
    return text + "\n" + " ".join(additions) if additions else text
