"""仅在创建或变更目录时检查本机文件系统。"""

import os
import sys
from dataclasses import replace
from pathlib import Path
from stat import S_ISDIR

from app.workspace.codes import WorkspaceCode
from app.workspace.errors import WorkspaceValidationError
from app.workspace.types import WorkspaceInput


def _directory_info(path: Path) -> tuple[str, os.stat_result]:
    if sys.platform != "darwin":
        return str(path), path.stat()

    import fcntl

    # macOS 的 resolve() 可能保留输入的大小写。用同一个描述符获取实际路径和目录身份。
    fd = os.open(path, os.O_EVTONLY | os.O_DIRECTORY)

    try:
        raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
        return os.fsdecode(raw.partition(b"\0")[0]), os.fstat(fd)
    finally:
        os.close(fd)


def normalize_directories(config: WorkspaceInput) -> WorkspaceInput:
    """解析真实目录并按文件系统身份去重，调用方应在线程中执行。"""
    if config.root_path is None:
        return config

    paths: list[str] = []
    seen: set[tuple[int, int]] = set()

    try:
        for value in (config.root_path, *config.additional_paths):
            path = Path(value).resolve(strict=True)
            name, info = _directory_info(path)
            key = (info.st_dev, info.st_ino)

            if not S_ISDIR(info.st_mode) or key in seen:
                raise WorkspaceValidationError(WorkspaceCode.PATH)

            seen.add(key)
            paths.append(name)

    except (OSError, UnicodeError) as exc:
        raise WorkspaceValidationError(WorkspaceCode.PATH) from exc

    return replace(
        config,
        root_path=paths[0],
        additional_paths=tuple(paths[1:]),
    )
