"""兼容 CLI 启动器；业务实现位于 src/email_agent。"""

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from email_agent.application.email_service import EmailAgent  # noqa: E402
from email_agent.cli import main  # noqa: E402

# 保留旧脚本使用的 from main import EmailAgent 入口。
__all__ = ["EmailAgent", "main"]


if __name__ == "__main__":
    # 把命令的退出码传给计划任务，便于区分执行成功和失败。
    raise SystemExit(main())
