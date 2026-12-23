"""监控概览、告警确认、手动检查和测试通知。"""

from flask import current_app, jsonify, request

from email_agent.web.auth import get_current_user, token_required

from .blueprint import bp
from .pagination import parse_pagination


def _monitoring():
    """获取当前工作台实例的监控服务。"""
    return current_app.extensions["services"].monitoring


@bp.get("/monitoring/summary")
@token_required
def monitoring_summary():
    """读取监控概览，服务未启用时返回 503。"""
    service = _monitoring()
    if service is None:
        return jsonify({"error": "运行监控尚未启用"}), 503
    return jsonify(service.summary())


@bp.get("/monitoring/alerts")
@token_required
def monitoring_alerts():
    """分页查询指定状态的告警，默认包含未确认和已确认的活跃告警。"""
    # 默认展示未恢复的告警，包括已经人工确认、仍待恢复的项目。
    statuses = [
        value.strip()
        for value in request.args.get("status", "open,acknowledged").split(",")
        if value.strip()
    ]
    if not statuses or not set(statuses) <= {"open", "acknowledged", "resolved"}:
        return jsonify({"error": "告警状态无效"}), 400
    try:
        page, page_size = parse_pagination()
    except (TypeError, ValueError):
        return jsonify({"error": "分页参数必须是整数"}), 400
    return jsonify(_monitoring().list_alerts(statuses, page, page_size))


@bp.get("/monitoring/alerts/<alert_id>")
@token_required
def monitoring_alert_detail(alert_id):
    """按告警 ID 读取详情，找不到记录时返回 404。"""
    detail = _monitoring().alert_detail(alert_id)
    if detail is None:
        return jsonify({"error": "告警不存在"}), 404
    return jsonify(detail)


@bp.post("/monitoring/alerts/<alert_id>/acknowledge")
@token_required
def monitoring_alert_acknowledge(alert_id):
    """确认告警时记录当前用户及确认原因。"""
    data = request.get_json(silent=True)
    reason = data.get("reason", "") if isinstance(data, dict) else ""
    if not isinstance(reason, str) or not 3 <= len(reason.strip()) <= 500:
        return jsonify({"error": "确认原因长度必须为 3-500 个字符"}), 400
    try:
        result = _monitoring().acknowledge(alert_id, get_current_user(), reason.strip())
    except KeyError:
        return jsonify({"error": "告警不存在"}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(result)


@bp.post("/monitoring/run")
@token_required
def monitoring_run():
    """立即执行一轮监控，命中通知条件时可能向外部渠道发送提醒。"""
    try:
        return jsonify(_monitoring().run_once())
    except Exception:
        return jsonify({"error": "运行监控执行失败"}), 500


@bp.post("/monitoring/test-notification")
@token_required
def monitoring_test_notification():
    """通过当前配置的通知渠道实际发送测试消息并返回发送结果。"""
    result = _monitoring().send_test_notification()
    if result.get("ok"):
        return jsonify(result)
    # 缺少通知配置时提示用户补充设置，其余发送失败按上游通知服务异常处理。
    status = 400 if result.get("error_code") == "not_configured" else 502
    return jsonify(result), status
