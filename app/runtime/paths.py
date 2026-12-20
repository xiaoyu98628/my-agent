"""定位应用数据目录和默认配置文件，不创建目录或文件。"""

import tomllib
from pathlib import Path


def data_dir() -> Path:
    """源码和可编辑安装使用项目目录，普通安装使用用户家目录。"""
    root = Path(__file__).resolve().parents[2]
    try:
        with (root / "pyproject.toml").open("rb") as file:
            project = tomllib.load(file).get("project", {})
    except FileNotFoundError:
        project = {}

    if not isinstance(project, dict):
        raise ValueError("pyproject.toml 中的 project 必须是表")

    base = root if project.get("name") == "my-agent" else Path.home()
    if not base.is_absolute():
        raise ValueError("应用数据目录必须是绝对路径")

    return base / ".my-agent"


def default_config_file() -> Path:
    """返回应用与迁移共用的默认配置文件路径。"""
    return data_dir() / "config.toml"
