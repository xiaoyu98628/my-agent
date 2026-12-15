"""提供统一的配置加载入口。"""

import os
from collections.abc import Mapping
from pathlib import Path

from app.config.settings import Settings


def load_settings(
    config_file: str | Path | None = None,
    *,
    overrides: Mapping[str, object] | None = None,
) -> Settings:
    """加载指定文件，未指定时查找当前目录的 config.toml。"""
    selected = config_file

    if selected is None:
        selected = os.environ.get("AGENT_CONFIG_FILE")

    if selected is not None and not str(selected).strip():
        raise ValueError("配置文件路径不能为空")

    path = Path(
        selected if selected is not None else "config.toml"
    ).expanduser().resolve()

    if path.exists() and not path.is_file():
        raise ValueError(f"配置路径不是普通文件：{path}")

    if selected is not None and not path.is_file():
        raise FileNotFoundError(f"配置文件不存在：{path}")

    return Settings(
        **{
            **(overrides or {}),
            "config_file": path,
        }
    )