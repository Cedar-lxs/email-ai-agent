"""Flask 应用工厂。"""

import logging
from dataclasses import dataclass
from pathlib import Path

from flask import Flask, jsonify, redirect, send_from_directory

from email_agent.application.case_search import CaseSearch
from email_agent.application.faq_candidates import FaqCandidates
from email_agent.application.manual_draft import ManualDraftService
from email_agent.application.support_analytics import SupportAnalytics
from email_agent.bootstrap import create_services
from email_agent.infrastructure.feedback_store import FeedbackStore
from email_agent.infrastructure.ticket_store import TicketStore
from email_agent.web.auth import AuthManager
from email_agent.web.routes import api


@dataclass
class WebServices:
    """当前 Flask 应用为各路由提供的业务服务。"""

    agent: object  # 提供邮件处理能力及其运行配置
    review: object  # 处理草稿修改、审批和拒绝
    knowledge: object  # 维护知识文件及检索索引
    monitoring: object = None  # 运行健康检查、管理告警和通知
    tickets: TicketStore | None = None  # 记录人工工单状态及跟进历史
    case_search: CaseSearch | None = None  # 检索可供人工参考的历史售后案例
    support_analytics: SupportAnalytics | None = None  # 按问题类型等维度汇总售后数据
    feedback: FeedbackStore | None = None  # 保存审核反馈，并按每封邮件的最新评价汇总
    manual_draft: ManualDraftService | None = None  # 为转人工的技术问题生成待审核草稿
    faq: FaqCandidates | None = None  # 从人工确认的案例提取候选，经审核后写入知识库

    def capture_faq(self, message_id: str, actor: str) -> None:
        """在原业务提交成功后尝试提取知识，提取失败时允许在邮件详情重新提名。"""
        if self.faq is None:
            return
        try:
            self.faq.capture(message_id, actor)
        except Exception as exc:
            # 不记录邮件编号、客户内容或异常正文，也不让附加操作影响已完成的评价和结案。
            logging.getLogger(__name__).warning(
                "FAQ 候选提取失败，可手动重试 (%s)", type(exc).__name__
            )


def create_app(agent=None, review=None, knowledge_service=None, testing=False):
    """组装工作台服务并注册 API 和前端页面路由，测试时可注入依赖。"""
    app = Flask(__name__)
    app.config.update(TESTING=testing, MAX_CONTENT_LENGTH=100 * 1024 * 1024)

    # 测试可以注入临时数据库和模拟服务。正常启动时，每个 Flask 应用只组装一次依赖。
    if agent is None:
        agent, review, knowledge_service = create_services()
    app.extensions["services"] = WebServices(
        agent=agent,
        review=review,
        knowledge=knowledge_service,
        monitoring=getattr(agent, "monitoring", None),
        tickets=TicketStore(agent.db),
        case_search=CaseSearch(agent.db),
        support_analytics=SupportAnalytics(agent.db),
        feedback=FeedbackStore(agent.db),
        manual_draft=ManualDraftService(agent, review),
        faq=FaqCandidates(agent.db, knowledge_service),
    )
    app.extensions["auth"] = AuthManager(agent.db)
    app.register_blueprint(api.bp)

    dist_dir = Path(__file__).parent / "dist"

    # 兼容历史邮件链接，重定向时保留原邮件 ID。
    @app.get("/mail")
    @app.get("/mail/<path:message_id>")
    def redirect_legacy_mail(message_id=None):
        """将旧邮件入口永久重定向到列表页或对应的详情页。"""
        target = "/mails" if message_id is None else f"/mails/{message_id}"
        return redirect(target, code=308)

    # 单独处理找不到的 API，避免前端把状态码为 200 的 HTML 首页当成接口响应。
    @app.route("/api", defaults={"path": ""})
    @app.route("/api/<path:path>")
    def missing_api(path):
        """为未注册的 API 路径返回 JSON 格式的 404 响应。"""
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
