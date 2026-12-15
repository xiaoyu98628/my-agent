"""提供统一的配置加载入口。"""

import os
from collections.abc import Mapping
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from filelock import FileLock

from app.config.app import AppSettings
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
    overrides: Mapping[str, object] | None = None,
) -> Settings:

    values = dict(overrides or {})
    app_values = values.get("app", {})

    if isinstance(app_values, AppSettings):
        app_values = app_values.model_dump()
    if not isinstance(app_values, Mapping):
        raise TypeError("overrides.app 必须是映射或 AppSettings")

    default_dir = os.environ.get(
        "AGENT_APP__DATA_DIR",
        str(AppSettings().data_dir),
    )
    raw_data_dir = app_values.get("data_dir", default_dir)
    if not isinstance(raw_data_dir, (str, Path)) or not str(raw_data_dir).strip():
        raise ValueError("data_dir 必须是非空路径")

    data_dir = Path(raw_data_dir).expanduser().resolve()

    selected = config_file
    if selected is None:
        selected = os.environ.get("AGENT_CONFIG_FILE")

    if selected is None:
        path = data_dir / "config.toml"
        _ensure_default_config(path)
    else:
        if not str(selected).strip():
            raise ValueError("配置文件路径不能为空")
        path = Path(selected).expanduser().resolve()

    if not path.is_file():
        if path.exists():
            raise ValueError(f"配置路径不是普通文件：{path}")
        raise FileNotFoundError(f"配置文件不存在：{path}")

    values["app"] = {**app_values, "data_dir": data_dir}
    values["config_file"] = path
    return Settings(**values)