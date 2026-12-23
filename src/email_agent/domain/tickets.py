"""人工工单的状态流转和操作输入约束。"""

from dataclasses import dataclass


class TicketConflict(Exception):
    """当前状态不允许操作或工单已被其他人更新，客户端应先刷新。"""


STATES = ("unassigned", "in_progress", "waiting_customer", "resolved")  # 工单从待认领到已解决的可用状态。
# 备注不会改变负责人或跟进周期。改派待客户回复的工单时，沿用等待状态。
_TRANSITIONS = {
    "claim": {"unassigned": "in_progress"},
    "assign": {
        "unassigned": "in_progress",
        "in_progress": "in_progress",
        "waiting_customer": "waiting_customer",
    },
    "wait": {"in_progress": "waiting_customer"},
    "resume": {"waiting_customer": "in_progress"},
    "resolve": {"in_progress": "resolved", "waiting_customer": "resolved"},
    "reopen": {"resolved": "in_progress"},
    "note": {state: state for state in STATES},
}


def clean_text(value: str, label: str, limit: int, *, multiline: bool = False) -> str:
    """去除首尾空白并检查字符数和控制字符，多行备注允许换行与制表符。"""
    if not isinstance(value, str):
        raise ValueError(f"{label}必须为文本")  # noqa: TRY004 - 业务输入校验统一对应 HTTP 400
    value = value.strip()
    if len(value) > limit:
        raise ValueError(f"{label}不能超过 {limit} 个字符")
    if any(ord(ch) < 32 and not (multiline and ch in "\n\r\t") for ch in value):
        raise ValueError(f"{label}含有无效字符")
    return value


@dataclass(frozen=True)
class TicketAction:
    """一次工单操作的输入快照，包含操作者看到的工单版本。"""

    action: str  # 认领、分派、结单等操作类型
    actor: str  # 执行本次操作的人员
    version: int  # 操作前读取的版本号，防止覆盖他人的变更
    note: str  # 处理说明，备注、结单和重开时必填
    assignee: str  # 分派时指定的新负责人，其他操作留空

    @classmethod
    def validate(cls, action, actor, version, note, assignee):
        """校验动作及其必填项，生成可用于状态变更的操作记录。"""
        if not isinstance(action, str) or action not in _TRANSITIONS:
            raise ValueError("不支持该工单操作")
        if type(version) is not int or version < 0:
            raise ValueError("工单版本必须为非负整数")
        actor = clean_text(actor, "操作人", 64)
        assignee = clean_text(assignee, "负责人", 64)
        note = clean_text(note, "备注", 1000, multiline=True)
        if not actor:
            raise ValueError("缺少操作人")
        if action == "assign" and not assignee:
            raise ValueError("请填写负责人")
        if action != "assign" and assignee:
            raise ValueError("仅分派操作可指定负责人")
        if action in ("note", "resolve", "reopen") and not note:
            raise ValueError("请填写处理备注")
        return cls(action, actor, version, note, assignee)

    def apply(self, status: str, assignee: str, version: int) -> tuple[str, str]:
        """核对版本和当前状态后返回新状态与负责人，冲突时要求刷新。"""
        if version != self.version:
            raise TicketConflict("工单已更新，请刷新后重试")
        target = _TRANSITIONS[self.action].get(status)
        if not target:
            raise TicketConflict("当前工单状态不允许此操作，请刷新后重试")
        if self.action == "claim":
            assignee = self.actor
        elif self.action == "assign":
            if self.assignee == assignee:
                raise ValueError("该人员已是当前负责人")
            assignee = self.assignee
        return target, assignee
