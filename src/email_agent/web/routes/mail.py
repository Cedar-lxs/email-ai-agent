"""邮件查询、附件下载、草稿审核和客户工单统计。"""

from io import BytesIO
from pathlib import Path

from flask import current_app, jsonify, request, send_file

from email_agent.application.delivery_service import DeliveryUncertainError
from email_agent.application.recipient_guard import recipient_details, verified_original
from email_agent.application.reply_review import matches_review
from email_agent.application.review_service import PendingDeliveryError
from email_agent.domain.support_types import TECHNICAL_TYPES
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
        "awaiting_confirmation",
        "historical_review",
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

    delivery_status, draft_body, draft_version = review.review_snapshot(mail)
    # 详情页展示处理当时保存的证据和决策。即使知识库已经更新，也不重新生成这封邮件的依据。
    retrieval = agent.db.parse_retrieval_trace(mail)
    if isinstance(retrieval.get("reply_review"), dict):
        report = retrieval["reply_review"]
        report["is_current"] = matches_review(report, draft_body)  # 复核是否仍对应当前正文
        report.pop("body_hash", None)
    media = agent.db.parse_media_manifest(mail)
    multimodal = agent.db.parse_multimodal_trace(mail)
    decision = agent.db.parse_decision_trace(mail)
    attachments = agent.db.parse_attachment_manifest(mail)
    reply_subject = agent.sender.build_reply_subject(mail["subject"])
    # 只为可处理的人工工单签发并发校验版本，已完成或投递中的邮件不展示操作。
    redraft_version = ""
    if delivery_status == "escalated":
        redraft_version = current_app.extensions["services"].manual_draft.version(message_id)

    return jsonify(
        {
            "mail": dict(mail),
            "delivery_status": delivery_status,
            "draft_body": draft_body,
            "draft_version": draft_version,
            "redraft_version": redraft_version,  # 工单、关联任务和原文的快照版本
            "redraft_categories": TECHNICAL_TYPES
            if redraft_version
            else [],  # 允许人工纠正的技术类别
            "retrieval": retrieval,
            "media": media,
            "multimodal": multimodal,
            "decision": decision,
            "attachments": attachments,
            "reply_subject": reply_subject,
            **recipient_details(getattr(agent, "mail_jobs", None), message_id, mail["sender"]),
        }
    )


@bp.get("/mails/<path:message_id>/original")
@token_required
def download_original(message_id):
    """原件强制下载，绝不在工作台同源页面执行原始 HTML。"""
    agent = current_app.extensions["services"].agent
    if not agent.db.get_email(message_id):
        return jsonify({"error": "邮件不存在"}), 404
    try:
        raw = verified_original(getattr(agent, "mail_jobs", None), message_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 404
    response = send_file(
        BytesIO(raw),
        as_attachment=True,
        download_name="original.eml",
        mimetype="application/octet-stream",
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    return response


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
    """对投递结果不明的操作返回 409，提示人工核实以防重复投递。"""
    return jsonify(
        {
            "status": "awaiting_confirmation",
            "error": "发送结果待确认，请先在异常处理中心核实，勿重复发送",
        }
    ), 409


def _review_payload():
    """仅省略字段才沿用旧草稿，解析失败或版本类型异常时不能继续审批。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None
    if "draft_version" in data and not isinstance(data["draft_version"], str):
        return None
    return data


@bp.post("/mails/<path:message_id>/redraft")
@token_required
def redraft_mail(message_id):
    """只接受版本和可选技术分类，操作人取自登录会话，禁止该入口指定收件人或发信。"""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or payload.keys() - {"version", "intent"}:
        return jsonify({"error": "请提交工单版本和可选分类"}), 400
    version = payload.get("version")
    category = payload.get("intent", "")
    if not isinstance(version, str) or len(version) != 64 or category not in ("", *TECHNICAL_TYPES):
        return jsonify({"error": "工单版本或技术分类无效"}), 400
    try:
        task = current_app.extensions["services"].manual_draft.submit(
            message_id, version, category, request.current_auth.username
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    return _redraft_progress(task, wait=request.headers.get("Prefer") != "respond-async")


@bp.get("/redrafts/<task>")
@token_required
def redraft_progress(task):
    """工作台短轮询后台起草任务，正文只能通过再次读取邮件详情获取。"""
    return _redraft_progress(task, wait=False)


def _redraft_progress(task, *, wait):
    """按任务结果返回处理状态或安全错误信息，不缓存未完成的响应。"""
    try:
        result = current_app.extensions["services"].manual_draft.result(
            task, request.current_auth.username, wait=wait
        )
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    if result is None:
        return jsonify({"task": task, "status": "running"}), 202, {"Cache-Control": "no-store"}
    if result.status != "draft_ready":
        code = {"conflict": 409, "unsupported": 422}.get(result.status, 502)
        return jsonify({"error": result.message}), code
    return jsonify({"status": result.status})


@bp.post("/mails/<path:message_id>/save")
@token_required
def save_draft(message_id):
    """保存人工编辑的回复正文。"""
    review = current_app.extensions["services"].review

    data = _review_payload()
    if data is None:
        return jsonify({"error": "草稿请求格式无效"}), 400
    body = data.get("body", "")

    if not isinstance(body, str) or not body.strip():
        return jsonify({"error": "回复内容不能为空"}), 400

    try:
        saved, version = review.save_edit(message_id, body, version=data.get("draft_version"))
        return jsonify({"message": "草稿已保存", "draft_body": saved, "draft_version": version})
    except (DeliveryUncertainError, PendingDeliveryError):
        return _pending_confirmation()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.post("/mails/<path:message_id>/approve")
@token_required
def approve_mail(message_id):
    """提交审核结果，未提供正文时沿用已保存的草稿。"""
    review = current_app.extensions["services"].review
    data = _review_payload()
    if data is None:
        return jsonify({"error": "审批请求格式无效，请重新核对草稿"}), 400
    body = data.get("body")
    if "body" in data and (not isinstance(body, str) or not body.strip()):
        return jsonify({"error": "回复内容不能为空"}), 400

    try:
        review.approve(
            message_id,
            actor=request.current_auth.username,
            body=body,
            version=data.get("draft_version"),
        )
        return jsonify({"message": "邮件已发送"})
    except (DeliveryUncertainError, PendingDeliveryError):
        return _pending_confirmation()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.post("/mails/<path:message_id>/reject")
@token_required
def reject_mail(message_id):
    """拒绝草稿时要求审核人给出原因。"""
    review = current_app.extensions["services"].review

    data = _review_payload()
    if data is None:
        return jsonify({"error": "拒绝请求格式无效"}), 400
    reason = data.get("reason", "")
    if not isinstance(reason, str) or not reason.strip():
        return jsonify({"error": "请填写拒绝原因"}), 400

    try:
        status = review.reject(
            message_id,
            reason.strip(),
            version=data.get("draft_version"),
            actor=request.current_auth.username,
        )
        if status == "escalated":
            return jsonify({"message": "草稿已退回原人工工单", "status": status})
        return jsonify({"message": "草稿已拒绝"})
    except (DeliveryUncertainError, PendingDeliveryError):
        return _pending_confirmation()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.post("/mails/delete")
@token_required
def delete_mails():
    """删除所选邮件并返回实际删除的邮件 ID。"""
    review = current_app.extensions["services"].review

    data = _review_payload()
    if data is None:
        return jsonify({"error": "删除请求格式无效"}), 400
    message_ids = data.get("message_ids", [])

    if (
        not isinstance(message_ids, list)
        or not message_ids
        or not all(isinstance(item, str) and item for item in message_ids)
    ):
        return jsonify({"error": "未选择邮件"}), 400

    try:
        deleted = review.delete(message_ids, version=data.get("draft_version"), draft_only=True)
        return jsonify({"message": f"已删除 {len(deleted)} 封邮件", "deleted": deleted})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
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
