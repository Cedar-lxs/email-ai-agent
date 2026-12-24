"""汇总工作台接口，供 Flask 应用工厂统一注册。"""

# 加载各业务模块时，路由装饰器会把视图绑定到同一个蓝图。
from . import (  # noqa: F401
    auth,
    faq_candidates,
    feedback,
    knowledge,
    mail,
    mail_filters,
    monitoring,
    operations,
    settings,
    support,
    tickets,
)
from .blueprint import bp

__all__ = ["bp"]
