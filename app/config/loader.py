"""负责初始化和读取指定位置的应用配置文件。"""

from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from filelock import FileLock

from app.config.settings import Settings


def _ensure_config(path: Path) -> None:
    if path.exists() or path.is_symlink():
        return

    path.parent.mkdir(parents=True, exist_ok=True)

    with FileLock(f"{path}.lock", timeout=10):
        if path.exists() or path.is_symlink():
            return

        template = files("app.config").joinpath("deploy", "config.toml")

        with TemporaryDirectory(dir=path.parent) as directory:
            temporary = Path(directory) / path.name
            temporary.write_bytes(template.read_bytes())

            # 仅当目标不存在时创建，避免覆盖其他程序刚写入的配置。
            try:
                path.hardlink_to(temporary)
            except FileExistsError:
                return


def load_settings(path: Path) -> Settings:
    """首次启动时初始化配置文件，已有文件只读。"""
    _ensure_config(path)

    if not path.is_file():
        raise ValueError(f"配置文件不可用：{path}")

    return Settings(config_file=path)
