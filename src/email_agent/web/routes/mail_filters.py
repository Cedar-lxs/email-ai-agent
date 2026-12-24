"""过滤箱和自定义收件规则接口，所有写操作只信任当前认证身份。"""

from flask import current_app, jsonify, request

from email_agent.infrastructure.mail_filter_store import MailFilterStore
from email_agent.web.auth import token_required

from .blueprint import bp
from .pagination import parse_pagination


def _store():
    """将过滤操作绑定到当前工作台的邮箱和原件存储。"""
    return MailFilterStore(current_app.extensions["services"].agent)


def _payload(*keys):
    """只允许提交明确声明的业务字段，拒绝伪造操作者或额外状态。"""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or set(payload) != set(keys):
        raise ValueError("请提交有效的过滤操作信息")
    return payload


@bp.get("/mail-filters")
@token_required
def list_filters():
    """返回过滤信头分页和当前规则，禁止浏览器缓存客户信息。"""
    query = request.args.get("query", "").strip()
    try:
        page, size = parse_pagination()
    except ValueError:
        return jsonify(error="页码及每页条数必须为整数"), 400
    if (page - 1) * size > 2**63 - 1 or len(query) > 200:
        return jsonify(error="页码过大或搜索条件过长"), 400
    store = _store()
    response = jsonify(**store.list_filtered(page, size, query), rules=store.rules())
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.post("/mail-filters/rules")
@token_required
def add_filter_rule():
    """新增发件地址名单或字面关键词，后续来信立即使用。"""
    try:
        data = _payload("kind", "value")
        rule_id = _store().add_rule(data["kind"], data["value"], request.current_auth.username)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(id=rule_id), 201


@bp.post("/mail-filters/rules/remove")
@token_required
def remove_filter_rule():
    """按不可复用的规则编号停用规则，不联动恢复任何原件。"""
    try:
        _store().remove_rule(_payload("id")["id"], request.current_auth.username)
    except LookupError as exc:
        return jsonify(error=str(exc)), 409
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=True)


@bp.post("/mail-filters/preview")
@token_required
def preview_mail():
    """按需预览一封仍被过滤的邮件，编号只从请求体读取，避免进入 URL 日志。"""
    try:
        data = _payload("source", "id")
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    try:
        response = jsonify(_store().preview(data["source"], data["id"]))
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.post("/mail-filters/restore")
@token_required
def restore_mail():
    """恢复选定的历史记录或原件，同一封邮件只能恢复一次。"""
    try:
        data = _payload("source", "id")
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    try:
        message_id = _store().restore(data["source"], data["id"], request.current_auth.username)
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    return jsonify(message_id=message_id)
