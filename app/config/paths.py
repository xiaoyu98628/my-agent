"""统一解析应用启动路径和数据文件路径，不创建目录或文件。"""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class AppPaths:
    """保存一次启动的路径结果，以及配置文件是否由应用默认选定。"""

    data_dir: Path
    config_file: Path
    use_default_config: bool


def _parse_path(value: str | Path, field: str) -> Path:
    if not isinstance(value, (str, Path)):
        raise TypeError(f"{field} 必须是字符串或 Path")

    text = str(value)
    if not text.strip() or "\x00" in text:
        raise ValueError(f"{field} 不能为空或包含空字符")

    return Path(value).expanduser()


def _default_data_dir(project_root: Path | None) -> Path:
    # 源码入口传入项目根目录，安装后的入口不依赖包所在位置。
    root = project_root if project_root is not None else Path.home()

    if not root.is_absolute():
        raise ValueError("应用默认目录的基准路径必须是绝对路径")

    return (root / ".my-agent").resolve()


def resolve_paths(
    *,
    project_root: Path | None,
    data_dir: str | Path | None = None,
    config_file: str | Path | None = None,
) -> AppPaths:
    """解析启动路径。显式传入的相对路径沿用调用时的工作目录。"""
    if data_dir is None:
        directory = _default_data_dir(project_root)
    else:
        directory = _parse_path(data_dir, "data_dir").resolve()

    if config_file is None:
        path = directory / "config.toml"
    else:
        path = _parse_path(config_file, "config_file").resolve()

    return AppPaths(
        data_dir=directory,
        config_file=path,
        use_default_config=config_file is None,
    )


def resolve_data_file(data_dir: Path, value: str | Path) -> Path:
    """解析受信任的应用文件配置，相对路径以数据目录为基准。"""
    if not data_dir.is_absolute():
        raise ValueError("data_dir 必须是绝对路径")

    path = _parse_path(value, "数据文件路径")

    if not path.name or path.name == "..":
        raise ValueError("数据文件路径必须包含文件名")

    return (path if path.is_absolute() else data_dir / path).resolve()
