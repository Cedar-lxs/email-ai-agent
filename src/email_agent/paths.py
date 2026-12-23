"""统一项目路径。"""

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ProjectPaths:
    """区分随代码部署的文件和可独立保留的运行数据。"""

    root: Path  # 当前代码所在的项目根目录
    runtime_root: Path  # 数据库、草稿等运行文件的基准目录
    source: Path  # Python 源码目录
    knowledge: Path  # 随项目部署的知识文件目录
    data: Path  # 运行数据库及相关数据目录
    drafts: Path  # 本地邮件草稿目录
    config: Path  # 项目的 YAML 配置文件路径


def get_project_paths() -> ProjectPaths:
    """解析项目路径，允许通过 EMAIL_AGENT_RUNTIME_ROOT 指定独立的数据目录。"""
    # 从当前文件定位项目，确保计划任务从其他目录启动时也能找到配置和知识库。
    root = Path(__file__).resolve().parents[2]
    # 升级时可让新代码继续使用原目录的数据库和草稿。相对路径以项目根目录为准。
    runtime_value = os.getenv("EMAIL_AGENT_RUNTIME_ROOT", "").strip()
    runtime_root = Path(runtime_value).expanduser() if runtime_value else root
    if not runtime_root.is_absolute():
        runtime_root = root / runtime_root
    runtime_root = runtime_root.resolve()
    return ProjectPaths(
        root=root,
        runtime_root=runtime_root,
        source=root / "src",
        knowledge=root / "knowledge",
        data=runtime_root / "data",
        drafts=runtime_root / "drafts",
        config=root / "config.yaml",
    )


def resolve_from_root(value: str | Path, root: Path | None = None) -> Path:
    """保留绝对路径，相对路径按指定目录或默认项目根目录拼接。"""
    path = Path(value)
    if path.is_absolute():
        return path
    return (root or get_project_paths().root) / path
