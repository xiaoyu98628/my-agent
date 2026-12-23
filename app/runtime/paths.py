"""确定应用数据目录和运行文件路径。"""

import tomllib
from pathlib import Path

from app.runtime.codes import RuntimeCode
from app.runtime.errors import DataDirError, HomeDirectoryError

CONFIG_FILENAME = "config.toml"
KEY_INDEX_FILENAME = "credential-key-id"
KEY_PENDING_FILENAME = f"{KEY_INDEX_FILENAME}.pending"


def data_dir() -> Path:
    """源码和可编辑安装使用项目目录，普通安装使用用户家目录。"""
    root = Path(__file__).resolve().parents[2]

    try:
        with (root / "pyproject.toml").open("rb") as file:
            project = tomllib.load(file).get("project", {})
    except FileNotFoundError:
        project = {}

    if not isinstance(project, dict):
        raise DataDirError(RuntimeCode.INVALID_PROJECT)

    try:
        base = root if project.get("name") == "my-agent" else Path.home()
    except RuntimeError as exc:
        raise HomeDirectoryError(RuntimeCode.HOME) from exc

    if not base.is_absolute():
        raise DataDirError(RuntimeCode.RELATIVE_DIR)

    return base / ".my-agent"


def default_config_file() -> Path:
    """返回应用与迁移共用的默认配置文件路径。"""
    return data_dir() / CONFIG_FILENAME


def is_reserved_path(target: Path, config_file: Path) -> bool:
    """检查已解析的目标路径是否占用配置、密钥索引或对应的锁文件。"""
    root = config_file.parent.resolve()
    names = (
        config_file.name,
        f"{config_file.name}.lock",
        KEY_INDEX_FILENAME,
        KEY_PENDING_FILENAME,
        f"{KEY_INDEX_FILENAME}.lock",
    )

    # 只保留根目录下的名称，也不能把这些文件名用作目录。
    if target.is_relative_to(root):
        parts = target.relative_to(root).parts
        if parts and any(parts[0].casefold() == name.casefold() for name in names):
            return True

    # 保留文件可能是符号链接，即使数据库尚未创建，也要检查链接指向的路径。
    for name in names:
        reserved = root / name
        if not reserved.is_symlink():
            continue

        linked = Path(str(reserved.resolve()).casefold())
        if Path(str(target).casefold()).is_relative_to(linked):
            return True

    # 已有数据库还可能通过硬链接占用同一文件。
    if target.exists():
        for name in names:
            try:
                if target.samefile(root / name):
                    return True
            except FileNotFoundError:
                # 索引和锁文件可能尚未创建，或已被其他进程移除。
                continue

    return False
