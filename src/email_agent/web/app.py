"""Flask 应用工厂。"""

from dataclasses import dataclass
from pathlib import Path

from flask import Flask, jsonify, redirect, send_from_directory

from email_agent.bootstrap import create_services
from email_agent.infrastructure.ticket_store import TicketStore
from email_agent.web.auth import AuthManager
from email_agent.web.routes import api


@dataclass
class WebServices:
    agent: object
    review: object
    knowledge: object
    monitoring: object = None
    tickets: TicketStore | None = None


def create_app(agent=None, review=None, knowledge_service=None, testing=False):
    app = Flask(__name__)
    app.config.update(TESTING=testing, MAX_CONTENT_LENGTH=100 * 1024 * 1024)

    # 测试可以注入临时数据库和模拟服务。正常启动时，每个 Flask 应用只组装一次依赖。
    if agent is None:
        agent, review, knowledge_service = create_services()
    app.extensions["services"] = WebServices(
        agent, review, knowledge_service, getattr(agent, "monitoring", None), TicketStore(agent.db)
    )
    app.extensions["auth"] = AuthManager(agent.db)
    app.register_blueprint(api.bp)

    dist_dir = Path(__file__).parent / "dist"

    # 兼容历史邮件链接，重定向时保留原邮件 ID。
    @app.get("/mail")
    @app.get("/mail/<path:message_id>")
    def redirect_legacy_mail(message_id=None):
        target = "/mails" if message_id is None else f"/mails/{message_id}"
        return redirect(target, code=308)

    # 单独处理找不到的 API，避免前端把状态码为 200 的 HTML 首页当成接口响应。
    @app.route("/api", defaults={"path": ""})
    @app.route("/api/<path:path>")
    def missing_api(path):
        return jsonify({"error": "API 接口不存在，请重启后端并刷新页面"}), 404

    @app.get("/")
    @app.get("/<path:path>")
    def serve_spa(path=""):
        """服务 Vue SPA，API 请求永不回退为 HTML。"""
        if path and (dist_dir / path).is_file():
            return send_from_directory(dist_dir, path)
        # 直接刷新详情页时，浏览器会向后端请求页面路径。返回入口文件后再由 Vue Router 匹配页面。
        if (dist_dir / "index.html").is_file():
            return send_from_directory(dist_dir, "index.html")
        return jsonify({"error": "前端应用未构建，请运行 npm run build"}), 503

    app.email_agent = agent
    return app
