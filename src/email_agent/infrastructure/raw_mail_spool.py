"""原始 RFC 822 报文的原子化本地存储."""

import hashlib
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


@dataclass(frozen=True)
class StoredRawMail:
    """原始邮件成功落盘后返回的文件位置与完整性信息。"""

    # 当前主机上的绝对路径，登记任务前转换为相对存储键。
    path: str
    # 原始报文的 SHA-256 十六进制摘要，用于核对内容是否一致。
    sha256: str
    # 原始报文字节数，包含邮件头及编码后的附件。
    size_bytes: int


class RawMailSpool:
    """按月暂存邮件原件，限制读取和清理操作的目录范围。"""

    def __init__(self, root, clock=None):
        """定位原件暂存区，首次保存邮件时再创建月份目录。"""
        # 解析后的暂存根目录，所有原件路径都必须位于其下。
        self.root = Path(root).resolve()
        # 用于按月分目录及计算孤立文件宽限期的本地时钟。
        self.clock = clock or datetime.now

    def _validated_path(self, value) -> Path:
        """解析原件路径，拒绝根目录本身、越界路径和重定向到其他位置的路径。"""
        raw = Path(value)
        candidate = raw if raw.is_absolute() else self.root / raw
        path = candidate.resolve()
        if path == self.root or self.root not in path.parents or path != candidate:
            raise ValueError("邮件文件不在原始邮件暂存目录内")
        return path

    def storage_key(self, path) -> str:
        """将有效文件位置转为相对根目录的存储键，统一使用正斜杠。"""
        return self._validated_path(path).relative_to(self.root).as_posix()

    def migration_key(self, value, digest: str) -> str:
        """迁移旧绝对路径时核对目录结构和当前暂存区内原件的摘要。"""
        path = Path(value)
        if not path.is_absolute():
            return self.storage_key(value)
        if (
            path.parent.parent.name != self.root.name
            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}", path.parent.name)
            or path.suffix != ".eml"
        ):
            raise ValueError("原件路径无法安全迁移")
        key = self.storage_key(self.root / path.parent.name / path.name)
        if hashlib.sha256(self.read(key)).hexdigest() != digest:
            raise ValueError("迁移原件的摘要不匹配")
        return key

    def store(self, job_id: str, raw_bytes: bytes) -> StoredRawMail:
        """将原始报文按任务编号保存为 EML，返回路径、摘要和字节数。"""
        safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(job_id))
        month_dir = self._validated_path(self.clock().strftime("%Y-%m"))
        month_dir.mkdir(parents=True, exist_ok=True)
        target = month_dir / f"{safe_id}.eml"
        # 临时文件和目标文件放在同一目录，写入并刷盘后再原子替换，避免读到半封邮件。
        temporary = month_dir / f".{safe_id}.{uuid.uuid4().hex}.tmp"
        try:
            with temporary.open("xb") as handle:
                handle.write(raw_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return StoredRawMail(
            str(target.resolve()), hashlib.sha256(raw_bytes).hexdigest(), len(raw_bytes)
        )

    def read(self, stored_path) -> bytes:
        """校验路径后读取原始报文字节，供后续 MIME 解析。"""
        return self._validated_path(stored_path).read_bytes()

    def discard(self, stored_path) -> bool:
        """删除指定原件，文件已不存在时返回 False。"""
        path = self._validated_path(stored_path)
        if not path.exists():
            return False
        path.unlink()
        return True

    def cleanup_orphans(self, referenced_paths, grace_seconds: int) -> list[str]:
        """清理超过秒级宽限期且不再被任务引用的原件，返回已删除路径。"""
        referenced = {str(self._validated_path(path)) for path in referenced_paths}
        # 留出从原文落盘到任务登记的时间，避免清理过程误删刚收到的邮件。
        cutoff = self.clock().timestamp() - max(0, int(grace_seconds))
        deleted = []
        if not self.root.exists():
            return deleted
        for path in sorted(self.root.rglob("*.eml")):
            resolved = self._validated_path(path)
            if str(resolved) in referenced or resolved.stat().st_mtime > cutoff:
                continue
            resolved.unlink()
            deleted.append(str(resolved))
        return deleted
