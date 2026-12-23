"""异常邮件任务的人工处理和投递结果确认。"""

from flask import current_app, jsonify, request

from email_agent.domain.mail_jobs import DeliveryCancelledError
from email_agent.infrastructure.mail_sender import SmtpOutcome
from email_agent.web.auth import token_required

from .blueprint import bp
from .pagination import parse_pagination


def _operation_reason():
    """校验写入人工操作记录的原因。"""
    reason = str((request.get_json(silent=True) or {}).get("reason", "")).strip()
    if not 3 <= len(reason) <= 500:
        raise ValueError("操作原因长度必须为 3-500 个字符")
    return reason


@bp.get("/operations/mail-jobs")
@token_required
def get_mail_jobs():
    """按任务状态分页查询，默认列出等待重试、死信和待确认任务。"""
    # 异常处理页只展示需要跟进的任务，正常处理中的任务由后台继续执行。
    raw_statuses = request.args.get("status", "retry_wait,dead_letter,awaiting_confirmation")
    statuses = tuple(value.strip() for value in raw_statuses.split(",") if value.strip())
    allowed = {"retry_wait", "dead_letter", "awaiting_confirmation"}
    if not statuses or not set(statuses) <= allowed:
        return jsonify({"error": "无效的任务状态"}), 400
    try:
        page, page_size = parse_pagination()
    except (TypeError, ValueError):
        return jsonify({"error": "分页参数必须是整数"}), 400
    payload = current_app.extensions["services"].agent.mail_jobs.list_jobs(
        statuses, page, page_size
    )
    return jsonify(payload)


@bp.get("/operations/mail-jobs/<job_id>")
@token_required
def get_mail_job(job_id):
    """查询单个任务的处理详情，任务不存在时返回 404。"""
    detail = current_app.extensions["services"].agent.mail_jobs.get_job_detail(job_id)
    if not detail:
        return jsonify({"error": "任务不存在"}), 404
    return jsonify(detail)


@bp.post("/operations/mail-jobs/<job_id>/retry")
@token_required
def retry_mail_job(job_id):
    """将符合重试条件的任务放回待处理队列，同时记录操作人和原因。"""
    try:
        # 重试将死信放回队列，由后台重新领取。投递结果不明的任务需要走确认或授权重发流程。
        row = current_app.extensions["services"].agent.mail_jobs.requeue_dead_letter(
            job_id, request.current_auth.username, _operation_reason()
        )
        return jsonify({"message": "任务已重新进入待处理队列", "job": dict(row)})
    except KeyError:
        return jsonify({"error": "任务不存在"}), 404
    except ValueError as exc:
        status = 409 if "状态" in str(exc) else 400
        return jsonify({"error": str(exc)}), status


@bp.post("/operations/mail-jobs/<job_id>/escalate")
@token_required
def escalate_mail_job(job_id):
    """按当前任务状态申请转人工处理，保留操作原因供复核。"""
    try:
        row = current_app.extensions["services"].agent.mail_jobs.escalate_job(
            job_id, request.current_auth.username, _operation_reason()
        )
        message = "任务已转人工"
        if row["status"] == "awaiting_confirmation":
            message = "已记录人工交接，发送结果仍需核实"
        return jsonify({"message": message, "job": dict(row)})
    except KeyError:
        return jsonify({"error": "任务不存在"}), 404
    except ValueError as exc:
        status = 409 if "状态" in str(exc) else 400
        return jsonify({"error": str(exc)}), status


@bp.post("/operations/deliveries/<delivery_id>/confirm-sent")
@token_required
def confirm_delivery_sent(delivery_id):
    """人工核实投递成功后更新记录，不触发二次发送。"""
    try:
        delivery = current_app.extensions["services"].agent.delivery.confirm_sent(
            delivery_id, request.current_auth.username, _operation_reason()
        )
        return jsonify({"message": "已确认发送", "delivery": dict(delivery)})
    except KeyError:
        return jsonify({"error": "投递记录不存在"}), 404
    except ValueError as exc:
        status = 409 if "状态" in str(exc) else 400
        return jsonify({"error": str(exc)}), status


@bp.post("/operations/deliveries/<delivery_id>/authorize-resend")
@token_required
def authorize_delivery_resend(delivery_id):
    """经人工授权发起重发，结果仍不明确时继续等待人工确认。"""
    try:
        replacement_id, result = current_app.extensions["services"].agent.delivery.authorize_resend(
            delivery_id, request.current_auth.username, _operation_reason()
        )
    except KeyError:
        return jsonify({"error": "投递记录不存在"}), 404
    except DeliveryCancelledError as exc:
        return jsonify({"error": str(exc)}), 409
    except ValueError as exc:
        status = 409 if "状态" in str(exc) else 400
        return jsonify({"error": str(exc)}), status
    # 每次授权重发都会生成新的投递记录，后续核对结果时使用本次的 ID。
    payload = {"delivery_id": replacement_id, "outcome": result.outcome.value}
    if result.outcome == SmtpOutcome.ACCEPTED:
        return jsonify(payload)
    if result.outcome == SmtpOutcome.UNCERTAIN:
        return jsonify({**payload, "error": "重发结果未知，已再次进入待确认"}), 409
    return jsonify({**payload, "error": "SMTP 尚未开始发送，可再次人工操作"}), 502
