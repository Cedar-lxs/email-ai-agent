"""工作台设置、发送模式和服务连接检查。"""

from pathlib import Path

from flask import current_app, jsonify, request

from email_agent.application.embedding_health import embedding_status
from email_agent.infrastructure.web_search import TavilyWebSearchClient
from email_agent.web.auth import token_required

from .blueprint import bp


def _public_settings(agent):
    """按字段白名单构造响应，避免将凭据随完整配置返回。"""
    config = agent.config
    mail, ai = config.get("mail", {}), config.get("ai", {})
    rag, workflow = config.get("rag", {}), config.get("workflow", {})
    search = config.get("web_search", {})
    health = embedding_status(getattr(agent, "retriever", None))
    reranker = getattr(getattr(agent, "retriever", None), "reranker", None)
    return {
        # 工作台保存的模式优先于配置文件。尚未保存过设置时才使用部署时的默认值。
        "mode": agent.db.get_setting("workflow_mode", workflow.get("mode", "semi_auto")),
        "mail": {
            key: mail.get(key)
            for key in (
                "account",
                "imap_server",
                "imap_port",
                "smtp_server",
                "smtp_port",
                "poll_interval",
            )
        },
        "ai": {key: ai.get(key) for key in ("provider", "api_base", "model", "company")},
        "rag": {
            "mode": rag.get("mode", "lexical"),
            "top_k": rag.get("top_k"),
            "min_confidence": rag.get("min_confidence"),
            "embedding_model": health["model"],
            "embedding_health": health,
            "reranker": reranker.describe() if reranker else None,  # 检索器实际加载的重排方式和状态
        },
        "reply_review_enabled": workflow.get("reply_review_enabled")
        is True,  # 新草稿是否复用现有模型复核
        "case_assistance_enabled": workflow.get("case_assistance_enabled")
        is True,  # 是否允许引用好评案例
        "auto_reply_types": workflow.get("auto_reply_types", []),
        "web_search": {
            "enabled": bool(search.get("enabled", False)),
            "provider": TavilyWebSearchClient.PROVIDER,
            # 仅报告本机配置是否就绪，不调用收费接口，也不返回密钥。
            "available": bool(getattr(getattr(agent, "web_search", None), "available", False)),
            "api_key_env": TavilyWebSearchClient.KEY_ENV,
            "auto_send_low_risk": bool(search.get("auto_send_low_risk", False)),
            "allowed_intents": search.get("allowed_intents", []),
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
    # 先持久化再更新当前实例，避免写库失败时本进程已经切换了发送模式。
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


@bp.post("/settings/test-embedding")
@token_required
def test_embedding_connection():
    """使用固定测试文本，连通性与本地索引覆盖率分别检查。"""
    agent = current_app.extensions["services"].agent
    return jsonify(embedding_status(getattr(agent, "retriever", None), probe=True))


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
