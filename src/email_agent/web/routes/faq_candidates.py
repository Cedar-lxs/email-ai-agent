"""候选知识的提名、查看与复核接口，统一使用当前账号及工作台防伪校验。"""

from urllib.parse import quote

from flask import current_app, jsonify, redirect, request

from email_agent.application.faq_candidates import FaqConflict
from email_agent.web.auth import token_required

from .blueprint import bp


def _reply(data, status=200):
    """候选草稿和处理状态不进入共享缓存。"""
    response = jsonify(data)
    response.headers["Cache-Control"] = "private, no-store"
    return response, status


def _message_id(value):
    """限制单次操作指向一封邮件，保留编号中合法的斜线和加号。"""
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        raise ValueError("请指定有效的邮件编号")
    return value


@bp.get("/faq-candidates")
@token_required
def faq_candidates_list():
    """读取指定状态的一页候选，默认展示待复核记录。"""
    try:
        page = int(request.args.get("page", "1"))
        return _reply(
            current_app.extensions["services"].faq.list_candidates(
                status=request.args.get("status", "pending"), page=page
            )
        )
    except ValueError:
        return _reply({"error": "候选状态或页码无效"}, 400)


@bp.get("/faq-candidates/availability")
@token_required
def faq_candidate_availability():
    """查询邮件能否提名，不生成候选。"""
    ids = request.args.getlist("message_id")
    try:
        key = _message_id(ids[0] if len(ids) == 1 else None)
        return _reply(current_app.extensions["services"].faq.availability(key))
    except ValueError as exc:
        return _reply({"error": str(exc)}, 400)


@bp.post("/faq-candidates/capture")
@token_required
def faq_candidate_capture():
    """人工选择已有交付或结案凭证的邮件，不接受客户端提供的来源内容。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.keys() != {"message_id"}:
        return _reply({"error": "仅允许提交邮件编号"}, 400)
    try:
        result = current_app.extensions["services"].faq.capture(
            _message_id(data["message_id"]), request.current_auth.username, manual=True
        )
        if not result:
            return _reply({"error": "邮件不符合条件，请确认已完成投递或人工结案"}, 409)
        return _reply(result)
    except ValueError as exc:
        return _reply({"error": str(exc)}, 400)


@bp.get("/faq-candidates/<int:key>/source")
@token_required
def faq_candidate_source(key):
    """在独立页面核对原件，只允许跳转到工作台内部的邮件详情。"""
    message_id = current_app.extensions["services"].faq.source_id(key) if key <= 2**63 - 1 else None
    if not message_id or message_id in (".", ".."):
        return _reply({"error": "来源已变更或候选已处理，请返回知识库刷新"}, 404)
    response = redirect("/mails/" + quote(message_id, safe=""))
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.post("/faq-candidates/<int:key>/<action>")
@token_required
def faq_candidate_review(key, action):
    """将当前审核人的操作交给服务层，拒绝越权修改状态、版本记录或发布来源。"""
    data = request.get_json(silent=True)
    expected = {
        "reject": {"version"},  # 拒绝不写入未保存的草稿。
        "save": {"version", "article"},  # 仅更新可编辑字段。
        "publish": {"version", "article", "confirmed"},  # 必须显式确认本次发布。
    }
    if not isinstance(data, dict) or data.keys() != expected.get(action) or key > 2**63 - 1:
        return _reply({"error": "审核操作或字段无效"}, 400)
    try:
        return _reply(
            current_app.extensions["services"].faq.review(
                key, action, actor=request.current_auth.username, **data
            )
        )
    except FaqConflict as exc:
        return _reply({"error": str(exc)}, 409)
    except LookupError:
        return _reply({"error": "候选不存在"}, 404)
    except ValueError as exc:
        return _reply({"error": str(exc)}, 400)
    except RuntimeError as exc:
        return _reply({"error": str(exc)}, 503)
