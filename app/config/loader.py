"""提供相互独立的 TOML 读取和首次启动初始化操作。"""

import tomllib
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from filelock import FileLock

from app.config.codes import ConfigCode
from app.config.errors import ConfigError


def read_config_file(path: Path) -> dict[str, object]:
    """只读配置，文件缺失时使用模型默认值，其他读取错误交给调用方。"""
    if not path.is_absolute():
        raise ConfigError(ConfigCode.RELATIVE_FILE)

    try:
        with path.open("rb") as file:
            return tomllib.load(file)
    except FileNotFoundError:
        if path.is_symlink():
            raise
        return {}


def ensure_config_file(path: Path) -> None:
    """并发首次启动时只发布一份完整模板，保留已有文件。"""
    if path.exists() or path.is_symlink():
        return

    path.parent.mkdir(
        mode=0o700,
        parents=True,
        exist_ok=True,
    )

    with FileLock(f"{path}.lock", timeout=10):
        if path.exists() or path.is_symlink():
            return

        template = files("app.config").joinpath("deploy", "config.toml")

        with TemporaryDirectory(dir=path.parent) as directory:
            temporary = Path(directory) / path.name

            # 在私有临时目录中设置好权限，再发布配置。
            temporary.write_bytes(template.read_bytes())
            temporary.chmod(0o600)

            # 仅当目标不存在时创建，避免覆盖其他程序刚写入的配置。
            try:
                path.hardlink_to(temporary)
            except FileExistsError:
                return
