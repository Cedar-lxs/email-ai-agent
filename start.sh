#!/usr/bin/env bash
# 从任意目录启动时，依赖、配置和静态资源均以项目根目录为准。
set -eu
CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

python="${EMAIL_AGENT_PYTHON:-python3}"
if ! "$python" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
    echo "[错误] 请安装 Python 3.10 及以上版本，或通过 EMAIL_AGENT_PYTHON 指定解释器。" >&2
    exit 1
fi

echo "[1/3] 检查 Python 依赖..."
if ! "$python" -c 'import flask, yaml, httpx, dotenv, docx, openpyxl, pypdf' 2>/dev/null; then
    "$python" -m pip install -r requirements.txt
fi

echo "[2/3] 检查前端构建..."
if [[ ! -f src/email_agent/web/dist/index.html ]]; then
    echo "[提示] 前端尚未构建，后端将继续启动，工作台暂时无法访问。"
    printf '请在另一终端执行 (cd %q && npm ci && npm run build)\n' "$PWD/frontend"
fi

echo "[3/3] 正在启动 Web 服务..."
echo "工作台地址为 http://127.0.0.1:${WEB_PORT:-8765}"
echo "首次访问时，请在浏览器中创建管理员账号。"
exec "$python" web_app.py
