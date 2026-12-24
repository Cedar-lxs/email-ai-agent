"""人工工单只登记跟进记录，所有邮件发送仍通过原有审核和投递流程。"""

from flask import current_app, jsonify, request

from email_agent.infrastructure.ticket_store import TicketConflict
from email_agent.web.auth import token_required

from .blueprint import bp
from .pagination import parse_pagination


def _tickets():
    """获取当前工作台绑定的人工工单存储。"""
    return current_app.extensions["services"].tickets


@bp.get("/tickets")
@token_required
def list_tickets():
    """按状态、关键词和负责人分页查询工单，默认显示未结工单。"""
    status = request.args.get("status", "open").strip()
    query = request.args.get("query", "").strip()
    assignee = request.args.get("assignee", "").strip()
    try:
        page, page_size = parse_pagination()
    except (ValueError, TypeError):
        return jsonify({"error": "工单页码和每页条数必须是整数"}), 400
    if (page - 1) * page_size > 2**63 - 1 or len(query) > 200 or len(assignee) > 64:
        return jsonify({"error": "工单页码过大或搜索条件过长"}), 400
    try:
        result = _tickets().list_tickets(
            status=status, page=page, page_size=page_size, query=query, assignee=assignee
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({**result, "page": page, "page_size": page_size})


def _message_id():
    """仅在请求中恰好有一个非空邮件编号时返回原值。"""
    values = request.args.getlist("message_id")
    return values[0] if len(values) == 1 and values[0].strip() else None


@bp.get("/tickets/detail")
@token_required
def get_ticket():
    """按来信编号查询工单，已退出人工流程的记录返回 404。"""
    message_id = _message_id()
    if not message_id:
        return jsonify({"error": "请指定唯一的工单编号"}), 400
    try:
        return jsonify(_tickets().get_ticket(message_id))
    except LookupError:
        return jsonify({"error": "工单不存在或已退出人工处理流程"}), 404


@bp.post("/tickets/actions")
@token_required
def update_ticket():
    """使用当前登录身份提交工单操作，版本冲突时返回 409 提示刷新。"""
    message_id = _message_id()
    if not message_id:
        return jsonify({"error": "请指定唯一的工单编号"}), 400
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or payload.keys() - {"action", "version", "note", "assignee"}:
        return jsonify({"error": "请提交有效的工单操作信息"}), 400
    version = payload.get("version")
    if type(version) is not int or version < 0:
        return jsonify({"error": "请先刷新工单以获取正确的版本"}), 400
    if not all(isinstance(payload.get(k, ""), str) for k in ("action", "note", "assignee")):
        return jsonify({"error": "操作、备注和负责人须为文本"}), 400

    try:
        # 操作人必须来自已验证的会话。指定负责人不授予其登录或审批权限。
        result = _tickets().update_ticket(
            message_id,
            action=payload.get("action", ""),
            actor=request.current_auth.username,
            version=version,
            note=payload.get("note", ""),
            assignee=payload.get("assignee", ""),
        )
    except TicketConflict as exc:
        return jsonify({"error": str(exc)}), 409
    except LookupError:
        return jsonify({"error": "工单不存在或已退出人工处理流程"}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if payload["action"] == "resolve":
        current_app.extensions["services"].capture_faq(message_id, request.current_auth.username)
    return jsonify(result)
