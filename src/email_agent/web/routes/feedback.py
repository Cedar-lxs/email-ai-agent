"""工作台质量反馈接口，操作人取自当前登录身份。"""

from flask import current_app, jsonify, request

from email_agent.infrastructure.feedback_store import FeedbackConflict
from email_agent.web.auth import token_required

from .blueprint import bp


def _private_json(data):
    """反馈和内部备注只返回当前会话，不允许浏览器及中间代理缓存。"""
    response = jsonify(data)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.get("/feedback/summary")
@token_required
def feedback_summary():
    """按最新反馈汇总每种标签的封数。"""
    return _private_json(current_app.extensions["services"].feedback.summary())


@bp.route("/feedback", methods=["GET", "POST"])
@token_required
def mail_feedback():
    """查询或追加单封邮件的评价。写入要求合法会话和当前评价版本。"""
    store = current_app.extensions["services"].feedback
    writing = request.method == "POST"  # 回写仅从请求体取字段，查询只读 URL 参数。
    if writing:
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or data.keys() - {
            "message_id",
            "code",
            "note",
            "version",
            "status",
        }:
            return jsonify({"error": "请提交有效的反馈信息"}), 400
        message_id = data.get("message_id")
    else:
        ids = request.args.getlist("message_id")
        message_id = ids[0] if len(ids) == 1 else None
    if not isinstance(message_id, str) or not message_id.strip() or len(message_id) > 4096:
        return jsonify({"error": "请指定唯一的邮件编号"}), 400
    try:
        if not writing:
            return _private_json(store.get(message_id))
        record = store.save(
            message_id,
            status=data.get("status"),
            version=data.get("version"),
            code=data.get("code"),
            note=data.get("note", ""),
            actor=request.current_auth.username,
        )
        if data.get("code") == "correct" and data.get("status") == "replied":
            current_app.extensions["services"].capture_faq(
                message_id, request.current_auth.username
            )
        return _private_json(record)
    except FeedbackConflict as exc:
        return jsonify({"error": str(exc)}), 409
    except LookupError:
        return jsonify({"error": "邮件不存在或当前不可评价"}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
