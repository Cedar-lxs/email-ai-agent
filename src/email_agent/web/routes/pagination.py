"""邮件、异常任务和告警列表共用的分页规则。"""

from flask import request


def parse_pagination() -> tuple[int, int]:
    """页码从 1 开始，每页最多 100 条。非整数交给调用方返回 400。"""
    page = max(1, int(request.args.get("page", 1)))
    page_size = min(100, max(1, int(request.args.get("page_size", 20))))
    return page, page_size
