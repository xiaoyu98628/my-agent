"""定义工作区、分组和分页快照。"""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, get_args
from uuid import UUID

from app.storage.versioning import is_valid_revision
from app.workspace.codes import WorkspaceCode
from app.workspace.errors import WorkspaceValidationError

type WorkspaceView = Literal[
    "active",
    "archived",
    "deleted",
]

type WorkspaceAction = Literal[
    "pin",
    "unpin",
    "archive",
    "unarchive",
    "delete",
    "restore",
]

WORKSPACE_VIEWS: tuple[str, ...] = get_args(
    WorkspaceView.__value__,
)

WORKSPACE_ACTIONS: tuple[str, ...] = get_args(
    WorkspaceAction.__value__,
)


def check_name(name: str) -> None:
    """名称允许包含空格，拒绝空白名称和控制字符。"""
    if not isinstance(name, str) or not name.strip() or not name.isprintable():
        raise WorkspaceValidationError(WorkspaceCode.INVALID)


def check_id(value: UUID) -> None:
    """在调用数据库之前检查标识类型。"""
    if not isinstance(value, UUID):
        raise WorkspaceValidationError(WorkspaceCode.INVALID)


def check_revision(value: int) -> None:
    """只接受数据库 BIGINT 能表示的正整数，拒绝 bool 和隐式类型转换。"""
    if not is_valid_revision(value):
        raise WorkspaceValidationError(WorkspaceCode.INVALID)


@dataclass(frozen=True, slots=True)
class GroupInfo:
    """分组快照，删除分组保留所有工作区。"""

    id: UUID
    name: str
    created_at: datetime
    updated_at: datetime
    revision: int


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkspaceInput:
    """工作区完整配置，空元组表示没有附加目录。"""

    name: str
    group_id: UUID | None = None
    root_path: str | None = None
    additional_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        check_name(self.name)

        if self.group_id is not None:
            check_id(self.group_id)

        if not isinstance(self.additional_paths, tuple) or len(self.additional_paths) > 15:
            raise WorkspaceValidationError(WorkspaceCode.PATH)

        if self.root_path is None:
            if self.additional_paths:
                raise WorkspaceValidationError(WorkspaceCode.PATH)

            return

        paths = (self.root_path, *self.additional_paths)

        for path in paths:
            if not isinstance(path, str) or "\x00" in path or not Path(path).is_absolute():
                raise WorkspaceValidationError(WorkspaceCode.PATH)

        if len(set(paths)) != len(paths):
            raise WorkspaceValidationError(WorkspaceCode.PATH)


@dataclass(frozen=True, slots=True)
class WorkspaceInfo:
    """工作区快照，后续修改使用 revision 校验版本。"""

    id: UUID
    config: WorkspaceInput
    pinned_at: datetime | None
    archived_at: datetime | None
    deleted_at: datetime | None
    created_at: datetime
    updated_at: datetime
    revision: int


@dataclass(frozen=True, slots=True)
class WorkspacePage:
    """按置顶时间和 ID 排序的一页工作区。"""

    items: tuple[WorkspaceInfo, ...]
    next_offset: int | None
