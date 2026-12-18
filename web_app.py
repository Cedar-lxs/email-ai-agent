"""兼容 Web 启动器；Flask 应用位于 src/email_agent/web。"""

import importlib
import os
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent / "src"
src_path = str(SRC)
# 把本项目的 src 放在搜索路径首位，避免启动时导入其他版本的同名包。
if src_path in sys.path:
    sys.path.remove(src_path)
sys.path.insert(0, src_path)

create_app = importlib.import_module("email_agent.web.app").create_app


if __name__ == "__main__":
    application = create_app()
    port = int(os.environ.get("WEB_PORT", "8765"))
    # 允许局域网访问，部署时应通过防火墙限定可信网段。
    application.run(host="0.0.0.0", port=port, debug=False, threaded=False)
