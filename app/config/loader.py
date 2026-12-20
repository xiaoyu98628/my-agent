"""初始化应用首次启动所需的配置文件。"""

from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from filelock import FileLock


def ensure_config_file(path: Path) -> None:
    """并发首次启动时只发布一份完整模板，保留已有文件。"""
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
