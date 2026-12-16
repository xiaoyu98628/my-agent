"""根据当前包的位置确定应用数据目录。"""

import tomllib
from pathlib import Path


def data_dir() -> Path:
    """源码和可编辑安装使用项目目录，普通安装使用用户家目录。"""
    root = Path(__file__).resolve().parents[2]
    metadata = root / "pyproject.toml"

    if metadata.is_file():
        with metadata.open("rb") as file:
            project = tomllib.load(file).get("project", {})

        if not isinstance(project, dict):
            raise ValueError("pyproject.toml 中的 project 必须是表")

        if project.get("name") == "my-agent":
            return root / ".my-agent"

    return Path.home() / ".my-agent"
