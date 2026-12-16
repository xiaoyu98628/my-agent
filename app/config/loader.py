"""提供统一的配置加载入口。"""

import os
from collections.abc import Mapping
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from filelock import FileLock

from app.config.app import AppSettings
from app.config.paths import resolve_paths
from app.config.settings import Settings


def _ensure_default_config(path: Path) -> None:
    if path.exists():
        return

    path.parent.mkdir(parents=True, exist_ok=True)

    with FileLock(str(path) + ".lock", timeout=10):
        if path.exists():
            return

        template = files("app.config").joinpath("deploy", "config.toml")

        with TemporaryDirectory(dir=path.parent) as directory:
            temporary_file = Path(directory) / path.name
            temporary_file.write_bytes(template.read_bytes())
            temporary_file.replace(path)


def load_settings(
    config_file: str | Path | None = None,
    *,
    project_root: Path | None,
    overrides: Mapping[str, object] | None = None,
) -> Settings:
    """加载启动配置，仅在未指定配置文件时初始化默认模板。"""
    values = dict(overrides or {})
    app_values = values.get("app", {})

    if isinstance(app_values, AppSettings):
        app_values = app_values.model_dump(exclude_unset=True)

    if not isinstance(app_values, Mapping):
        raise TypeError("overrides.app 必须是映射或 AppSettings")

    raw_data_dir = app_values.get("data_dir")

    if "data_dir" not in app_values:
        raw_data_dir = os.environ.get("AGENT_APP__DATA_DIR")
    elif not isinstance(raw_data_dir, (str, Path)):
        raise TypeError("data_dir 必须是字符串或 Path")

    selected = config_file if config_file is not None else os.environ.get("AGENT_CONFIG_FILE")

    paths = resolve_paths(
        project_root=project_root,
        data_dir=raw_data_dir,
        config_file=selected,
    )

    path = paths.config_file

    if paths.use_default_config:
        _ensure_default_config(path)

    if not path.is_file():
        if path.exists():
            raise ValueError(f"配置路径不是普通文件：{path}")

        raise FileNotFoundError(f"配置文件不存在：{path}")

    values["app"] = {**app_values, "data_dir": paths.data_dir}
    values["config_file"] = path

    return Settings(**values)