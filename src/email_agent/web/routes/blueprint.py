"""业务模块共用的 API 蓝图，统一维护 URL 前缀和端点命名空间。"""

from flask import Blueprint

bp = Blueprint("api", __name__, url_prefix="/api")
