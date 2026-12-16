"""邮件查询、附件下载、草稿审核和客户工单统计。"""

from pathlib import Path

from flask import current_app, jsonify, request, send_file

from email_agent.application.delivery_service import DeliveryUncertainError
from email_agent.application.review_service import PendingDeliveryError
from email_agent.domain.mail_jobs import DeliveryCancelledError
from email_agent.web.auth import token_required

from .blueprint import bp
from .pagination import parse_pagination


@bp.get("/mails")
@token_required
def get_mails():
    """按状态和关键词查询邮件，返回指定页及匹配总数。"""
    agent = current_app.extensions["services"].agent

    status = request.args.get("status", "draft_ready")
    query = request.args.get("q", "").strip()
    try:
        page, page_size = parse_pagination()
    except (TypeError, ValueError):
        return jsonify({"error": "分页参数必须是整数"}), 400

    if status not in {
        "draft_ready",
        "replied",
        "escalated",
        "rejected",
        "failed",
        "pending",
        "skipped_self",
        "all",
    }:
        status = "draft_ready"

    total = agent.db.count_emails(status, query)
    offset = (page - 1) * page_size
    mails = []
    if offset < total:
        rows = agent.db.get_emails(status, query, limit=page_size, offset=offset)
        mails = [dict(row) for row in rows]

    return jsonify({"mails": mails, "total": total, "page": page, "page_size": page_size})


@bp.get("/mails/<path:message_id>")
@token_required
def get_mail_detail(message_id):
    """读取原始邮件、审核草稿和生成回复时的决策依据。"""
    agent = current_app.extensions["services"].agent
    review = current_app.extensions["services"].review

    mail = agent.db.get_email(message_id)
    if not mail:
        return jsonify({"error": "邮件不存在"}), 404

    # 审核通过后或发送进程中断时，原决策可能仍是待审核。投递账本记录实际待核实的正文。
    uncertain = review.uncertain_delivery(message_id)
    delivery_status = "awaiting_confirmation" if uncertain else mail["status"]
    draft_body = uncertain["body"] if uncertain else review.draft_body(mail)
    # 详情页展示处理当时保存的证据和决策。即使知识库已经更新，也不重新生成这封邮件的依据。
    retrieval = agent.db.parse_retrieval_trace(mail)
    media = agent.db.parse_media_manifest(mail)
    multimodal = agent.db.parse_multimodal_trace(mail)
    decision = agent.db.parse_decision_trace(mail)
    attachments = agent.db.parse_attachment_manifest(mail)
    reply_subject = agent.sender.build_reply_subject(mail["subject"])

    return jsonify(
        {
            "mail": dict(mail),
            "delivery_status": delivery_status,
            "draft_body": draft_body,
            "retrieval": retrieval,
            "media": media,
            "multimodal": multimodal,
            "decision": decision,
            "attachments": attachments,
            "reply_subject": reply_subject,
        }
    )


@bp.get("/mails/<path:message_id>/media/<media_id>")
@token_required
def get_mail_media(message_id, media_id):
    """只返回当前邮件清单中位于媒体目录内的文件。"""
    agent = current_app.extensions["services"].agent
    mail = agent.db.get_email(message_id)
    if not mail:
        return jsonify({"error": "邮件不存在"}), 404
    manifest = agent.db.parse_media_manifest(mail)
    record = next((item for item in manifest if item.get("media_id") == media_id), None)
    if not record:
        return jsonify({"error": "媒体文件不存在"}), 404
    path = Path(record.get("path", "")).resolve()
    media_root = Path(getattr(agent, "media_root", Path("data") / "media")).resolve()
    if media_root not in path.parents or not path.is_file():
        return jsonify({"error": "媒体文件不可访问"}), 404
    return send_file(path, mimetype=record.get("content_type") or None)


@bp.get("/mails/<path:message_id>/attachments/<attachment_id>")
@token_required
def get_mail_attachment(message_id, attachment_id):
    """按邮件清单查找附件，解析实际路径后校验存储目录。"""
    agent = current_app.extensions["services"].agent
    mail = agent.db.get_email(message_id)
    if not mail:
        return jsonify({"error": "邮件不存在"}), 404

    manifest = agent.db.parse_attachment_manifest(mail)
    record = next((item for item in manifest if item.get("attachment_id") == attachment_id), None)
    if not record:
        return jsonify({"error": "附件不存在"}), 404

    path = Path(record.get("path", "")).resolve()
    # 对实际路径做目录归属校验，避免附件目录中的链接指向外部文件。
    attachment_root = Path(agent.attachment_storage.root).resolve()
    if attachment_root not in path.parents or not path.is_file():
        return jsonify({"error": "附件不可访问"}), 404
    return send_file(path, mimetype=record.get("content_type") or None)


def _pending_confirmation():
    return jsonify(
        {
            "status": "awaiting_confirmation",
            "error": "发送结果待确认，请先在异常处理中心核实，勿重复发送",
        }
    ), 409


@bp.post("/mails/<path:message_id>/save")
@token_required
def save_draft(message_id):
    """保存人工编辑的回复正文。"""
    review = current_app.extensions["services"].review

    data = request.get_json(silent=True) or {}
    body = data.get("body", "")

    if not body.strip():
        return jsonify({"error": "回复内容不能为空"}), 400

    try:
        review.edit(message_id, body)
        return jsonify({"message": "草稿已保存"})
    except (DeliveryUncertainError, PendingDeliveryError):
        return _pending_confirmation()
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.post("/mails/<path:message_id>/approve")
@token_required
def approve_mail(message_id):
    """提交审核结果，未提供正文时沿用已保存的草稿。"""
    review = current_app.extensions["services"].review
    data = request.get_json(silent=True) or {}
    # 缺少正文时使用已保存的草稿。显式提交空字符串时保留原值，让审核服务拒绝空回复。
    body = data["body"] if "body" in data else None

    try:
        review.approve(
            message_id,
            actor=request.current_auth.username,
            body=body,
        )
        return jsonify({"message": "邮件已发送"})
    except (DeliveryUncertainError, PendingDeliveryError):
        return _pending_confirmation()
    except DeliveryCancelledError as exc:
        return jsonify({"error": str(exc)}), 409
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.post("/mails/<path:message_id>/reject")
@token_required
def reject_mail(message_id):
    """拒绝草稿时要求审核人给出原因。"""
    review = current_app.extensions["services"].review

    data = request.get_json(silent=True) or {}
    reason = data.get("reason", "").strip()

    if not reason:
        return jsonify({"error": "请填写拒绝原因"}), 400

    try:
        review.reject(message_id, reason)
        return jsonify({"message": "草稿已拒绝"})
    except (DeliveryUncertainError, PendingDeliveryError):
        return _pending_confirmation()
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.post("/mails/delete")
@token_required
def delete_mails():
    """删除所选邮件并返回实际删除的邮件 ID。"""
    review = current_app.extensions["services"].review

    data = request.get_json(silent=True) or {}
    message_ids = data.get("message_ids", [])

    if not message_ids:
        return jsonify({"error": "未选择邮件"}), 400

    try:
        deleted = review.delete(message_ids)
        return jsonify({"message": f"已删除 {len(deleted)} 封邮件", "deleted": deleted})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.get("/mails/stats")
@token_required
def get_stats():
    """汇总邮件状态、发送模式、待处理任务和告警数量。"""
    agent = current_app.extensions["services"].agent

    counts = agent.db.get_status_counts()
    mode = agent.db.get_setting("workflow_mode", agent.config["workflow"]["mode"])

    monitoring_counts = {"open": 0, "active": 0, "critical": 0, "warning": 0}
    monitoring = current_app.extensions["services"].monitoring
    if monitoring is not None:
        try:
            alerts = monitoring.summary().get("alerts", {})
            monitoring_counts = {
                key: int(alerts.get(key, 0)) for key in ("open", "active", "critical", "warning")
            }
        except Exception:
            # 监控不可用时保留默认计数，邮件列表仍能展示其余统计。
            pass

    return jsonify(
        {
            "counts": counts,
            "mode": mode,
            "operations": agent.mail_jobs.get_operation_counts(),
            "monitoring": monitoring_counts,
        }
    )


@bp.get("/customers/<path:sender_email>/history")
@token_required
def get_customer_history(sender_email):
    """按发件人统计全部工单，最近的工单明细最多返回 100 条。"""
    try:
        limit = min(100, max(1, int(request.args.get("limit", 20))))
    except (TypeError, ValueError):
        return jsonify({"error": "limit must be an integer"}), 400
    sender_email = sender_email.strip()
    if not sender_email:
        return jsonify({"error": "Customer email is required"}), 400
    db = current_app.extensions["services"].agent.db
    rows = db.get_customer_history(sender_email, limit)
    return jsonify(
        {
            "customer": sender_email,
            "tickets": [dict(row) for row in rows],
            "total": db.count_customer_tickets(sender_email),
        }
    )


@bp.get("/tickets/stats/today")
@token_required
def get_today_ticket_stats():
    """按本地日期汇总当天工单状态和意图分布。"""
    return jsonify(current_app.extensions["services"].agent.db.get_today_ticket_stats())
