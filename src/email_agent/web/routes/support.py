"""已登录的工作台才可查看汇总或搜索内部参考案例。"""

from flask import current_app, jsonify, request

from email_agent.domain.support_types import SUPPORT_TYPES
from email_agent.web.auth import token_required

from .blueprint import bp


def _private_json(data):
    """返回内部售后数据，并要求浏览器和代理不存储响应。"""
    response = jsonify(data)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.get("/support/analytics")
@token_required
def support_analytics():
    """返回售后分类、处理状态等汇总数据，供工作台图表使用。"""
    return _private_json(current_app.extensions["services"].support_analytics.summary())


@bp.post("/cases/search")
@token_required
def search_support_cases():
    """校验邮件编号、关键词和分类筛选条件，最多返回 20 条参考案例。"""
    # 关键词及原邮件编号放在请求体中，避免写进 HTTP 访问日志。
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.keys() - {"message_id", "q", "intent", "limit"}:
        return jsonify({"error": "无效的检索条件"}), 400
    if any(not isinstance(data.get(k, ""), str) for k in ("message_id", "q", "intent")):
        return jsonify({"error": "检索条件必须为文本"}), 400
    mid = data.get("message_id", "")
    query = data.get("q", "").strip()
    intent = data.get("intent", "").strip()
    limit = data.get("limit", 5)
    if (
        type(limit) is not int
        or not 1 <= limit <= 20
        or len(query) > 200
        or len(mid) > 4096
        or (intent and intent not in SUPPORT_TYPES)
    ):
        return jsonify({"error": "请检查类型、检索词长度及结果数量"}), 400
    try:
        result = current_app.extensions["services"].case_search.search(
            message_id=mid, query=query, intent=intent, limit=limit
        )
    except LookupError:
        return jsonify({"error": "源邮件不存在或已删除"}), 404
    except ValueError:
        return jsonify({"error": "请检查输入的检索条件"}), 400
    return _private_json(result)
