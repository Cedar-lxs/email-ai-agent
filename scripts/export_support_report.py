"""在项目根目录运行 python scripts/export_support_report.py，生成可离线打开的售后图表。"""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import date
from itertools import count
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_agent.application.support_analytics import SupportAnalytics
from email_agent.config import load_config
from email_agent.infrastructure.database import EmailDB
from email_agent.infrastructure.mail_scope import register_mail_scope
from email_agent.paths import get_project_paths, resolve_from_root


class _ReportDB(EmailDB):
    """复用邮件统计查询。导出时不执行应用启动时的建表、迁移或日志模式切换。"""

    def __init__(self, conn: sqlite3.Connection):
        """接收调用方的只读连接，避免导出时执行数据库初始化。"""
        self.conn = conn  # 导出期间使用的只读连接，生命周期由调用方管理
        register_mail_scope(conn)


def read_summary(source: Path) -> dict:
    """在同一只读快照中统计售后数据，仅返回图表允许展示的字段。"""
    uri = source.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=15)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        summary = SupportAnalytics(_ReportDB(conn)).summary()

    # 图表只接收固定维度和计数。接口将来增加的字段不得默认进入离线文件。
    fields = (
        "as_of",
        "generated_at",
        "excluded",
        "fallback_dates",
        "unknown_dates",
        "technical_types",
        "types",
    )
    columns = ("day", "type", "status", "reason", "count")
    return {
        **{key: summary[key] for key in fields},
        "rows": [{key: row[key] for key in columns} for row in summary["rows"]],
    }


def render(frontend: Path, report: dict) -> bytes:
    """将汇总数据交给前端打包，检查构建结果后返回独立 HTML 文件的字节。"""
    node = shutil.which("node")
    if not node:
        raise RuntimeError("未找到 Node.js，请先检查前端运行环境。")
    # dotenv 已将本机凭据加载到当前进程。打包子进程只继承启动工具所需的系统变量。
    allowed = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    result = subprocess.run(
        [node, "scripts/export-support.mjs"],
        cwd=frontend,
        env=env,
        input=json.dumps(report, ensure_ascii=False, allow_nan=False).encode("utf-8"),
        capture_output=True,
        timeout=120,
    )
    if result.returncode or not result.stdout.startswith(b"<!doctype html>"):
        raise RuntimeError("离线图表打包失败，请检查前端依赖和售后分析组件。")
    return result.stdout


def save_report(root: Path, day: str, html: bytes) -> Path:
    """将报告保存到项目输出目录，同日重名时追加序号并返回实际路径。"""
    output = root / "outputs"
    output.mkdir(exist_ok=True)
    if output.resolve() != output:
        raise RuntimeError("输出目录指向项目外部，已停止导出。")
    stem = f"售后分析-{date.fromisoformat(day).isoformat()}"
    # 独占创建保证并发导出也不会替换已有文件。
    for index in count(1):
        destination = output / (f"{stem}.html" if index == 1 else f"{stem}-{index}.html")
        try:
            with destination.open("xb") as stream:
                stream.write(html)
        except FileExistsError:
            continue
        return destination


def main() -> int:
    """读取项目配置并生成离线售后报告，成功时输出相对路径并返回零。"""
    try:
        config = load_config()
        paths = get_project_paths()
        source = resolve_from_root(config["database"]["path"], paths.runtime_root)
        report = read_summary(source)
        html = render(paths.root / "frontend", report)
        output = save_report(paths.root, report["as_of"], html)
    except (OSError, sqlite3.Error, ValueError, KeyError, subprocess.TimeoutExpired):
        print("导出失败，请检查项目配置、数据库和输出目录。", file=sys.stderr)
        return 1
    except RuntimeError as error:
        print(error, file=sys.stderr)
        return 1
    print(output.relative_to(paths.root))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
