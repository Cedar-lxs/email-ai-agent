"""应用依赖组装。"""

from email_agent.application.email_service import EmailAgent
from email_agent.application.knowledge_service import KnowledgeService


def create_services(config_path=None):
    agent = EmailAgent(config_path)
    # 工作台和邮件处理共用检索器，使知识库重建后的索引在当前进程内立即生效。
    knowledge = KnowledgeService(
        agent.retriever.knowledge_dir,
        agent.retriever,
        health_reporter=agent.health_reporter,
    )
    return agent, agent.review, knowledge
