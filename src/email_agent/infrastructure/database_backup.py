"""运行期间用 SQLite 原生备份取得一致快照，包含 WAL 中已提交的更改。"""

import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile


def backup_database(source: Path, destination: Path) -> Path:
    """在同一目录先完整写入并校验，再将临时文件发布为可用备份。"""
    source = source.resolve(strict=True)
    deadline = time.monotonic() + 120

    def check_timeout(_status, _remaining, _total):
        """作为 SQLite 备份进度回调，达到两分钟时限即中止备份。"""
        if time.monotonic() >= deadline:
            raise TimeoutError("数据库长时间忙碌，备份未完成")

    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=15)) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='processed_emails'"
        ).fetchone():
            raise ValueError("数据库缺少邮件记录表")
        destination.mkdir(parents=True, exist_ok=True)
        prefix = datetime.now().strftime("emails-%Y%m%d-%H%M%S-")
        with NamedTemporaryFile(
            dir=destination, prefix=prefix, suffix=".partial", delete=False
        ) as tmp:
            staging = Path(tmp.name)
        try:
            with closing(sqlite3.connect(staging)) as target:
                db.backup(target, pages=256, progress=check_timeout, sleep=0.1)
                # 快照可单文件转移，无需同步 WAL 或 SHM 辅助文件。
                target.execute("PRAGMA journal_mode=DELETE")
                if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("备份完整性检查未通过")
            result = staging.with_suffix(".db")
            if result.exists():
                raise FileExistsError("备份文件已存在")
            return staging.rename(result)
        finally:
            staging.unlink(missing_ok=True)
