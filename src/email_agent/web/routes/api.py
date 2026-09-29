"""API 路由：认证和邮件管理。"""
from pathlib import Path

from flask import Blueprint, current_app, make_response, request, jsonify, send_file
from email_agent.infrastructure.mail_sender import SmtpOutcome
from email_agent.web.auth import (
    clear_auth_cookies,
    current_identity,
    get_auth_manager,
    get_current_user,
    set_auth_cookies,
    token_required,
)

bp = Blueprint("api", __name__, url_prefix="/api")


def _string_fields(*names):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None
    values = tuple(data.get(name, "") for name in names)
    return values if all(isinstance(value, str) for value in values) else None


# ============================================================
# 认证相关 API
# ============================================================

@bp.get("/auth/status")
def auth_status():
    manager = get_auth_manager()
    identity = current_identity()
    if identity and identity.source == "cookie":
        csrf_token = request.cookies.get(manager.CSRF_COOKIE_NAME, "")
        if not manager.verify_csrf(identity, csrf_token):
            manager.revoke_session(identity.token)
            identity = None
    payload = {
        "setup_required": manager.setup_required(),
        "authenticated": bool(identity),
    }
    if identity:
        payload["username"] = identity.username
    return jsonify(payload)


@bp.post("/auth/setup")
def setup_admin():
    manager = get_auth_manager()
    if not manager.setup_required():
        return jsonify({"error": "管理员已经初始化", "setup_required": False}), 409
    fields = _string_fields("username", "password", "confirm_password")
    if fields is None:
        return jsonify({"error": "用户名和密码格式无效"}), 400
    username, password, confirm_password = fields
    username = username.strip()
    if password != confirm_password:
        return jsonify({"error": "两次输入的密码不一致"}), 400
    created, error = manager.setup_admin(username, password)
    if not created:
        status = 409 if not manager.setup_required() else 400
        return jsonify({"error": error, "setup_required": manager.setup_required()}), status
    token, csrf_token = manager.create_session(username)
    response = make_response(jsonify({
        "username": username,
        "csrf_token": csrf_token,
        "message": "管理员创建成功",
    }), 201)
    return set_auth_cookies(response, token, csrf_token)


@bp.post("/auth/login")
def login():
    """用户登录"""
    fields = _string_fields("username", "password")
    if fields is None:
        return jsonify({"error": "用户名和密码格式无效"}), 400
    username, password = fields
    username = username.strip()

    if not username or not password:
        return jsonify({"error": "用户名和密码不能为空"}), 400
    if len(username) > 64 or len(password) > 256:
        return jsonify({"error": "用户名或密码长度无效"}), 400

    manager = get_auth_manager()
    if manager.setup_required():
        return jsonify({"error": "请先创建管理员", "setup_required": True}), 409
    client_key = request.remote_addr or "unknown"
    retry_after = manager.lock_seconds(username, client_key)
    if retry_after:
        response = jsonify({"error": "登录尝试过多，请稍后再试"})
        response.status_code = 429
        response.headers["Retry-After"] = str(retry_after)
        return response
    if not manager.verify_password(username, password):
        retry_after = manager.record_login_failure(username, client_key)
        if retry_after:
            response = jsonify({"error": "登录尝试过多，请稍后再试"})
            response.status_code = 429
            response.headers["Retry-After"] = str(retry_after)
            return response
        return jsonify({"error": "用户名或密码错误"}), 401

    manager.clear_login_failures(username, client_key)
    token, csrf_token = manager.create_session(username)
    response = make_response(jsonify({
        "username": username,
        "csrf_token": csrf_token,
        "message": "登录成功"
    }))
    return set_auth_cookies(response, token, csrf_token)


@bp.get("/auth/verify")
@token_required
def verify_token():
    """验证 token"""
    return jsonify({
        "username": get_current_user(),
        "message": "认证有效"
    })


@bp.post("/auth/logout")
@token_required
def logout():
    """登出"""
    identity = request.current_auth
    if identity.token:
        get_auth_manager().revoke_session(identity.token)
    return clear_auth_cookies(jsonify({"message": "已登出"}))


@bp.post("/auth/password")
@token_required
def change_password():
    identity = request.current_auth
    if identity.source == "api_token":
        return jsonify({"error": "API 令牌不能修改管理员密码"}), 403
    fields = _string_fields("current_password", "new_password", "confirm_password")
    if fields is None:
        return jsonify({"error": "密码格式无效"}), 400
    current_password, new_password, confirm_password = fields
    if any(len(value) > 256 for value in fields):
        return jsonify({"error": "密码长度不能超过 256 位"}), 400
    if new_password != confirm_password:
        return jsonify({"error": "两次输入的新密码不一致"}), 400
    changed, error = get_auth_manager().change_password(
        identity.username, current_password, new_password
    )
    if not changed:
        status = 401 if error == "当前密码错误" else 400
        return jsonify({"error": error}), status
    return clear_auth_cookies(jsonify({"message": "密码已修改，请重新登录"}))


# ============================================================
# 邮件相关 API
# ============================================================

@bp.get("/mails")
@token_required
def get_mails():
    """获取邮件列表"""
    from flask import current_app
    agent = current_app.extensions["services"].agent

    status = request.args.get("status", "draft_ready")
    query = request.args.get("q", "").strip()
    try:
        page = max(1, int(request.args.get("page", 1)))
        page_size = min(100, max(1, int(request.args.get("page_size", 20))))
    except (TypeError, ValueError):
        return jsonify({"error": "分页参数必须是整数"}), 400

    if status not in {"draft_ready", "replied", "escalated", "rejected", "failed", "pending", "skipped_self", "all"}:
        status = "draft_ready"

    all_mails = agent.db.get_emails(status, query)
    total = len(all_mails)

    # 分页
    start = (page - 1) * page_size
    end = start + page_size
    mails = [dict(row) for row in all_mails[start:end]]

    return jsonify({
        "mails": mails,
        "total": total,
        "page": page,
        "page_size": page_size
    })


@bp.get("/mails/<path:message_id>")
@token_required
def get_mail_detail(message_id):
    """获取邮件详情"""
    from flask import current_app
    agent = current_app.extensions["services"].agent
    review = current_app.extensions["services"].review

    mail = agent.db.get_email(message_id)
    if not mail:
        return jsonify({"error": "邮件不存在"}), 404

    draft_body = review.draft_body(mail)
    retrieval = agent.db.parse_retrieval_trace(mail)
    media = agent.db.parse_media_manifest(mail)
    multimodal = agent.db.parse_multimodal_trace(mail)
    decision = agent.db.parse_decision_trace(mail)
    attachments = agent.db.parse_attachment_manifest(mail)
    reply_subject = agent.sender.build_reply_subject(mail["subject"])

    return jsonify({
        "mail": dict(mail),
        "draft_body": draft_body,
        "retrieval": retrieval,
        "media": media,
        "multimodal": multimodal,
        "decision": decision,
        "attachments": attachments,
        "reply_subject": reply_subject
    })


@bp.get("/mails/<path:message_id>/media/<media_id>")
@token_required
def get_mail_media(message_id, media_id):
    """Serve stored mail media listed in the DB manifest."""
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
    """Serve a manifest-listed attachment from the configured storage root."""
    agent = current_app.extensions["services"].agent
    mail = agent.db.get_email(message_id)
    if not mail:
        return jsonify({"error": "邮件不存在"}), 404

    manifest = agent.db.parse_attachment_manifest(mail)
    record = next(
        (item for item in manifest if item.get("attachment_id") == attachment_id), None
    )
    if not record:
        return jsonify({"error": "附件不存在"}), 404

    path = Path(record.get("path", "")).resolve()
    attachment_root = Path(agent.attachment_storage.root).resolve()
    if attachment_root not in path.parents or not path.is_file():
        return jsonify({"error": "附件不可访问"}), 404
    return send_file(path, mimetype=record.get("content_type") or None)


@bp.post("/mails/<path:message_id>/save")
@token_required
def save_draft(message_id):
    """保存草稿"""
    from flask import current_app
    review = current_app.extensions["services"].review

    data = request.get_json(silent=True) or {}
    body = data.get("body", "")

    if not body.strip():
        return jsonify({"error": "回复内容不能为空"}), 400

    try:
        review.edit(message_id, body)
        return jsonify({"message": "草稿已保存"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.post("/mails/<path:message_id>/approve")
@token_required
def approve_mail(message_id):
    """批准并发送"""
    from flask import current_app
    review = current_app.extensions["services"].review
    data = request.get_json(silent=True) or {}
    body = data["body"] if "body" in data else None

    try:
        review.approve(
            message_id,
            actor=request.current_auth.username,
            body=body,
        )
        return jsonify({"message": "邮件已发送"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.post("/mails/<path:message_id>/reject")
@token_required
def reject_mail(message_id):
    """拒绝草稿"""
    from flask import current_app
    review = current_app.extensions["services"].review

    data = request.get_json(silent=True) or {}
    reason = data.get("reason", "").strip()

    if not reason:
        return jsonify({"error": "请填写拒绝原因"}), 400

    try:
        review.reject(message_id, reason)
        return jsonify({"message": "草稿已拒绝"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.post("/mails/delete")
@token_required
def delete_mails():
    """删除邮件"""
    from flask import current_app
    review = current_app.extensions["services"].review

    data = request.get_json(silent=True) or {}
    message_ids = data.get("message_ids", [])

    if not message_ids:
        return jsonify({"error": "未选择邮件"}), 400

    try:
        deleted = review.delete(message_ids)
        return jsonify({
            "message": f"已删除 {len(deleted)} 封邮件",
            "deleted": deleted
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.get("/knowledge")
@token_required
def get_knowledge():
    """获取知识文件和索引状态。"""
    service = current_app.extensions["services"].knowledge
    files = [
    {
        "name": service.relative_name(path),
        "filename": path.name,
        "directory": path.relative_to(service.knowledge_dir).parent.as_posix() or "root",
        "suffix": path.suffix.upper().lstrip("."),
        "size": path.stat().st_size,
        "editable": service.is_editable_article(path),
    }
    for path in service.list_files()
   ]
    try:
        stats = service.retriever.get_stats()
    except Exception as exc:
        stats = {"entries": 0, "sources": len(files), "mode": "degraded",
                 "vector": {}, "errors": [f"索引状态读取失败：{exc}"]}
    return jsonify({"files": files, "index": stats})


@bp.post("/knowledge/upload")
@token_required
def upload_knowledge():
    """上传知识文件并重建索引。"""
    service = current_app.extensions["services"].knowledge
    try:
        count = service.upload(request.files.getlist("files"))
        return jsonify({"message": f"成功上传 {count} 个知识文件", "count": count,
                        "index": service.retriever.get_stats()})
    except (ValueError, OSError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"知识文件上传失败：{exc}"}), 500


@bp.post("/knowledge/articles/preview")
@token_required
def preview_knowledge_article():
    """校验结构化知识并生成规范 Markdown。"""
    service = current_app.extensions["services"].knowledge
    try:
        article, filename, markdown = service.render_article(request.get_json(silent=True) or {})
        return jsonify({"filename": filename, "article": article, "markdown": markdown})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@bp.post("/knowledge/articles")
@token_required
def create_knowledge_article():
    """创建结构化知识文件并重建索引。"""
    service = current_app.extensions["services"].knowledge
    try:
        result = service.save_article(request.get_json(silent=True) or {})
        return jsonify({"message": "知识条目已保存", **result}), 201
    except (ValueError, FileNotFoundError, OSError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"知识条目保存失败：{exc}"}), 500


@bp.get("/knowledge/articles/<path:filename>")
@token_required
def get_knowledge_article(filename):
    """读取由知识表单生成的文档。"""
    service = current_app.extensions["services"].knowledge
    try:
        return jsonify(service.read_article(filename))
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValueError, OSError) as exc:
        return jsonify({"error": str(exc)}), 400


@bp.put("/knowledge/articles/<path:filename>")
@token_required
def update_knowledge_article(filename):
    """更新结构化知识文件并重建索引。"""
    service = current_app.extensions["services"].knowledge
    try:
        result = service.save_article(request.get_json(silent=True) or {}, filename)
        return jsonify({"message": "知识条目已更新", **result})
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValueError, OSError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"知识条目更新失败：{exc}"}), 500


@bp.post("/knowledge/delete")
@token_required
def delete_knowledge():
    """删除知识文件并重建索引。"""
    service = current_app.extensions["services"].knowledge
    names = (request.get_json(silent=True) or {}).get("names", [])
    if not isinstance(names, list) or not names:
        return jsonify({"error": "请选择至少一个知识文件"}), 400
    try:
        count = service.delete(names)
        return jsonify({"message": f"已删除 {count} 个知识文件", "count": count,
                        "index": service.retriever.get_stats()})
    except Exception as exc:
        return jsonify({"error": f"知识文件删除失败：{exc}"}), 500


@bp.post("/knowledge/rebuild")
@token_required
def rebuild_knowledge():
    """手动重建知识索引。"""
    service = current_app.extensions["services"].knowledge
    try:
        result = service.rebuild()
        stats = service.retriever.get_stats()
        if result.errors:
            return jsonify({"error": "索引重建存在错误：" + "；".join(result.errors),
                            "index": stats}), 400
        return jsonify({"message": "知识索引重建完成", "index": stats})
    except Exception as exc:
        return jsonify({"error": f"索引重建失败：{exc}"}), 500


def _public_settings(agent):
    config = agent.config
    mail, ai = config.get("mail", {}), config.get("ai", {})
    rag, workflow = config.get("rag", {}), config.get("workflow", {})
    return {
        "mode": agent.db.get_setting("workflow_mode", workflow.get("mode", "semi_auto")),
        "mail": {key: mail.get(key) for key in (
            "account", "imap_server", "imap_port", "smtp_server", "smtp_port", "poll_interval")},
        "ai": {key: ai.get(key) for key in ("provider", "api_base", "model", "company")},
        "rag": {"mode": rag.get("mode", "lexical"), "top_k": rag.get("top_k"),
                "min_confidence": rag.get("min_confidence"),
                "embedding_model": rag.get("embedding", {}).get("model", "")},
        "auto_reply_types": workflow.get("auto_reply_types", []),
        "web_search": {
            "enabled": bool(config.get("web_search", {}).get("enabled", False)),
            "provider": config.get("web_search", {}).get("provider", ""),
            "api_key_env": config.get("web_search", {}).get("api_key_env", "BOCHA_API_KEY"),
            "auto_send_low_risk": bool(config.get("web_search", {}).get("auto_send_low_risk", False)),
            "allowed_intents": config.get("web_search", {}).get("allowed_intents", []),
        },
        "config_file": Path("config.yaml").as_posix(),
    }


@bp.get("/settings")
@token_required
def get_settings():
    """返回不含密码和 API Key 的运行配置。"""
    return jsonify(_public_settings(current_app.extensions["services"].agent))


@bp.put("/settings/mode")
@token_required
def update_mode():
    """即时更新运行模式并持久化到数据库设置。"""
    agent = current_app.extensions["services"].agent
    mode = (request.get_json(silent=True) or {}).get("mode", "")
    if mode not in {"semi_auto", "full_auto"}:
        return jsonify({"error": "无效的发送模式"}), 400
    agent.db.set_setting("workflow_mode", mode)
    agent.mode = mode
    return jsonify({"message": "发送模式已更新", "mode": mode})


@bp.post("/settings/test-mail")
@token_required
def test_mail_connection():
    """登录 IMAP 后立即断开，不读取或发送邮件。"""
    fetcher = current_app.extensions["services"].agent._fetcher()
    try:
        fetcher.connect()
        return jsonify({"message": "IMAP 邮箱连接成功"})
    except Exception as exc:
        return jsonify({"error": f"IMAP 邮箱连接失败：{exc}"}), 502
    finally:
        fetcher.disconnect()


@bp.post("/settings/test-ai")
@token_required
def test_ai_connection():
    """发送最小请求验证当前 AI 服务配置。"""
    agent = current_app.extensions["services"].agent
    try:
        response = agent.ai._call_llm("Reply with exactly: OK", max_tokens=8).strip()
        if not response:
            raise ValueError("AI 服务返回空响应")
        return jsonify({"message": "AI 服务连接成功", "response": response[:80]})
    except Exception as exc:
        return jsonify({"error": f"AI 服务连接失败：{exc}"}), 502


def _operation_reason():
    reason = str((request.get_json(silent=True) or {}).get("reason", "")).strip()
    if not 3 <= len(reason) <= 500:
        raise ValueError("操作原因长度必须为 3-500 个字符")
    return reason


@bp.get("/operations/mail-jobs")
@token_required
def get_mail_jobs():
    raw_statuses = request.args.get(
        "status", "retry_wait,dead_letter,awaiting_confirmation"
    )
    statuses = tuple(
        value.strip() for value in raw_statuses.split(",") if value.strip()
    )
    allowed = {"retry_wait", "dead_letter", "awaiting_confirmation"}
    if not statuses or not set(statuses) <= allowed:
        return jsonify({"error": "无效的任务状态"}), 400
    try:
        page = max(1, int(request.args.get("page", 1)))
        page_size = min(100, max(1, int(request.args.get("page_size", 20))))
    except (TypeError, ValueError):
        return jsonify({"error": "分页参数必须是整数"}), 400
    payload = current_app.extensions["services"].agent.mail_jobs.list_jobs(
        statuses, page, page_size
    )
    return jsonify(payload)


@bp.get("/operations/mail-jobs/<job_id>")
@token_required
def get_mail_job(job_id):
    detail = current_app.extensions["services"].agent.mail_jobs.get_job_detail(job_id)
    if not detail:
        return jsonify({"error": "任务不存在"}), 404
    return jsonify(detail)


@bp.post("/operations/mail-jobs/<job_id>/retry")
@token_required
def retry_mail_job(job_id):
    try:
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
    try:
        row = current_app.extensions["services"].agent.mail_jobs.escalate_job(
            job_id, request.current_auth.username, _operation_reason()
        )
        return jsonify({"message": "任务已转人工", "job": dict(row)})
    except KeyError:
        return jsonify({"error": "任务不存在"}), 404
    except ValueError as exc:
        status = 409 if "状态" in str(exc) else 400
        return jsonify({"error": str(exc)}), status


@bp.post("/operations/deliveries/<delivery_id>/confirm-sent")
@token_required
def confirm_delivery_sent(delivery_id):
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
    try:
        replacement_id, result = (
            current_app.extensions["services"].agent.delivery.authorize_resend(
                delivery_id, request.current_auth.username, _operation_reason()
            )
        )
    except KeyError:
        return jsonify({"error": "投递记录不存在"}), 404
    except ValueError as exc:
        status = 409 if "状态" in str(exc) else 400
        return jsonify({"error": str(exc)}), status
    payload = {"delivery_id": replacement_id, "outcome": result.outcome.value}
    if result.outcome == SmtpOutcome.ACCEPTED:
        return jsonify(payload)
    if result.outcome == SmtpOutcome.UNCERTAIN:
        return jsonify({**payload, "error": "重发结果未知，已再次进入待确认"}), 409
    return jsonify({**payload, "error": "SMTP 尚未开始发送，可再次人工操作"}), 502


def _monitoring():
    return current_app.extensions["services"].monitoring


@bp.get("/monitoring/summary")
@token_required
def monitoring_summary():
    service = _monitoring()
    if service is None:
        return jsonify({"error": "运行监控尚未启用"}), 503
    return jsonify(service.summary())


@bp.get("/monitoring/alerts")
@token_required
def monitoring_alerts():
    statuses = [
        value.strip()
        for value in request.args.get("status", "open,acknowledged").split(",")
        if value.strip()
    ]
    if not statuses or not set(statuses) <= {"open", "acknowledged", "resolved"}:
        return jsonify({"error": "告警状态无效"}), 400
    try:
        page = max(1, int(request.args.get("page", 1)))
        page_size = min(100, max(1, int(request.args.get("page_size", 20))))
    except (TypeError, ValueError):
        return jsonify({"error": "分页参数必须是整数"}), 400
    return jsonify(_monitoring().list_alerts(statuses, page, page_size))


@bp.get("/monitoring/alerts/<alert_id>")
@token_required
def monitoring_alert_detail(alert_id):
    detail = _monitoring().alert_detail(alert_id)
    if detail is None:
        return jsonify({"error": "告警不存在"}), 404
    return jsonify(detail)


@bp.post("/monitoring/alerts/<alert_id>/acknowledge")
@token_required
def monitoring_alert_acknowledge(alert_id):
    data = request.get_json(silent=True)
    reason = data.get("reason", "") if isinstance(data, dict) else ""
    if not isinstance(reason, str) or not 3 <= len(reason.strip()) <= 500:
        return jsonify({"error": "确认原因长度必须为 3-500 个字符"}), 400
    try:
        result = _monitoring().acknowledge(
            alert_id, get_current_user(), reason.strip()
        )
    except KeyError:
        return jsonify({"error": "告警不存在"}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(result)


@bp.post("/monitoring/run")
@token_required
def monitoring_run():
    try:
        return jsonify(_monitoring().run_once())
    except Exception:
        return jsonify({"error": "运行监控执行失败"}), 500


@bp.post("/monitoring/test-notification")
@token_required
def monitoring_test_notification():
    result = _monitoring().send_test_notification()
    if result.get("ok"):
        return jsonify(result)
    status = 400 if result.get("error_code") == "not_configured" else 502
    return jsonify(result), status


@bp.get("/mails/stats")
@token_required
def get_stats():
    """获取统计信息"""
    from flask import current_app
    agent = current_app.extensions["services"].agent

    counts = agent.db.get_status_counts()
    mode = agent.db.get_setting("workflow_mode", agent.config["workflow"]["mode"])

    monitoring_counts = {"open": 0, "active": 0, "critical": 0, "warning": 0}
    monitoring = current_app.extensions["services"].monitoring
    if monitoring is not None:
        try:
            alerts = monitoring.summary().get("alerts", {})
            monitoring_counts = {
                key: int(alerts.get(key, 0))
                for key in ("open", "active", "critical", "warning")
            }
        except Exception:
            pass

    return jsonify({
        "counts": counts,
        "mode": mode,
        "operations": agent.mail_jobs.get_operation_counts(),
        "monitoring": monitoring_counts,
    })

@bp.get("/customers/<path:sender_email>/history")
@token_required
def get_customer_history(sender_email):
    """Return a customer ticket history summary."""
    try:
        limit = min(100, max(1, int(request.args.get("limit", 20))))
    except (TypeError, ValueError):
        return jsonify({"error": "limit must be an integer"}), 400
    sender_email = sender_email.strip()
    if not sender_email:
        return jsonify({"error": "Customer email is required"}), 400
    rows = current_app.extensions["services"].agent.db.get_customer_history(
        sender_email, limit
    )
    return jsonify({
        "customer": sender_email,
        "tickets": [dict(row) for row in rows],
        "total": len(rows),
    })


@bp.get("/tickets/stats/today")
@token_required
def get_today_ticket_stats():
    """Return local-date ticket status and intent counts."""
    return jsonify(current_app.extensions["services"].agent.db.get_today_ticket_stats())
