"""解析启动配置来源，按需初始化默认配置文件并加载 Settings。"""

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
    if path.exists() or path.is_symlink():
        return

    path.parent.mkdir(parents=True, exist_ok=True)

    with FileLock(f"{path}.lock", timeout=10):
        if path.exists() or path.is_symlink():
            return

        template = files("app.config").joinpath("deploy", "config.toml")

        with TemporaryDirectory(dir=path.parent) as directory:
            temporary_file = Path(directory) / path.name
            temporary_file.write_bytes(template.read_bytes())

            # 仅在目标仍不存在时发布完整模板，避免覆盖其他进程刚创建的配置。
            try:
                path.hardlink_to(temporary_file)
            except FileExistsError:
                return


def _app_overrides(value: object) -> dict[str, object]:
    if isinstance(value, AppSettings):
        return value.model_dump(exclude_unset=True)

    if not isinstance(value, Mapping):
        raise TypeError("overrides.app 必须是映射或 AppSettings")

    return dict(value)


def load_settings(
    config_file: str | Path | None = None,
    *,
    project_root: Path | None,
    overrides: Mapping[str, object] | None = None,
) -> Settings:
    """加载启动配置。源码入口提供项目根目录，安装入口显式传入 None。"""
    values = dict(overrides or {})

    # 覆盖项只能是业务配置字段，禁止透传 BaseSettings 的构造参数。
    allowed = Settings.model_fields.keys() - {"config_file"}
    unknown = values.keys() - allowed

    if unknown:
        raise ValueError(f"不支持的配置覆盖项：{', '.join(sorted(unknown))}")

    app = _app_overrides(values.get("app", {}))

    if "data_dir" in app:
        data_dir = app["data_dir"]

        if not isinstance(data_dir, (str, Path)):
            raise TypeError("overrides.app.data_dir 必须是字符串或 Path")
    else:
        data_dir = os.environ.get("AGENT_APP__DATA_DIR")

    if config_file is None:
        config_file = os.environ.get("AGENT_CONFIG_FILE")

    paths = resolve_paths(
        project_root=project_root,
        data_dir=data_dir,
        config_file=config_file,
    )

    path = paths.config_file

    if paths.use_default_config:
        _ensure_default_config(path)

    if not path.is_file():
        if path.exists():
            raise ValueError(f"配置路径不是普通文件：{path}")

        raise FileNotFoundError(f"配置文件不存在：{path}")

    app["data_dir"] = paths.data_dir
    values["app"] = app
    values["config_file"] = path

    return Settings.model_validate(values)
