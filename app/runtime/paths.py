"""确定应用数据目录和默认配置文件路径。"""

import tomllib
from pathlib import Path

from app.runtime.codes import RuntimeCode
from app.runtime.errors import DataDirError, HomeDirectoryError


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
    return data_dir() / "config.toml"
