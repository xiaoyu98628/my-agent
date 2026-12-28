"""管理工作区和一级分组，目录检查在数据库事务之外执行。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid7

from app.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_OFFSET, is_valid_page_size
from app.storage.database import Database, repository_transaction
from app.storage.errors import DatabaseConstraintError
from app.validation import MAX_DISPLAY_NAME_CHARS
from app.workspace.codes import WorkspaceCode
from app.workspace.errors import WorkspaceError, WorkspaceValidationError
from app.workspace.paths import normalize_directories
from app.workspace.persistence.constraints import workspace_constraint
from app.workspace.persistence.repository import WorkspaceRepository
from app.workspace.types import (
    WORKSPACE_ACTIONS,
    WORKSPACE_VIEWS,
    GroupInfo,
    WorkspaceAction,
    WorkspaceInfo,
    WorkspaceInput,
    WorkspacePage,
    WorkspaceView,
    check_id,
    check_name,
    check_revision,
)


def _check_config(config: WorkspaceInput) -> None:
    if not isinstance(config, WorkspaceInput) or len(config.name) > MAX_DISPLAY_NAME_CHARS:
        raise WorkspaceValidationError(WorkspaceCode.INVALID)


def _check_group_name(name: str) -> None:
    check_name(name)

    if len(name) > MAX_DISPLAY_NAME_CHARS:
        raise WorkspaceValidationError(WorkspaceCode.INVALID)


def _check_limit(limit: int) -> None:
    if not is_valid_page_size(limit):
        raise WorkspaceValidationError(WorkspaceCode.INVALID)


def _translate_write_config(
    exc: DatabaseConstraintError,
) -> WorkspaceError | None:
    """只翻译工作区配置写入阶段能够识别的数据库约束。"""
    code = workspace_constraint(exc)

    if code is None:
        return None

    return WorkspaceError(code)


class WorkspaceService:
    """管理工作区及其目录元数据，不移动文件，也不授予工具访问权限。"""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def create_group(self, name: str) -> GroupInfo:
        """创建一级分组。"""
        _check_group_name(name)

        async with repository_transaction(
            self._database,
            WorkspaceRepository,
            final_write=True,
        ) as repo:
            return await repo.add_group(
                uuid7(),
                name=name,
                now=datetime.now(UTC),
            )

    async def list_groups(
        self,
        *,
        after_id: UUID | None = None,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> tuple[GroupInfo, ...]:
        """按 ID 升序查询分组，用本页最后一个 ID 继续。"""
        _check_limit(limit)

        if after_id is not None:
            check_id(after_id)

        async with repository_transaction(
            self._database,
            WorkspaceRepository,
        ) as repo:
            return await repo.list_groups(
                after_id=after_id,
                limit=limit,
            )

    async def rename_group(
        self,
        group_id: UUID,
        *,
        name: str,
        expected_revision: int,
    ) -> GroupInfo:
        """按版本重命名分组，记录已删除或版本失效时返回冲突。"""
        check_id(group_id)
        _check_group_name(name)
        check_revision(expected_revision)

        async with repository_transaction(
            self._database,
            WorkspaceRepository,
            final_write=True,
        ) as repo:
            group = await repo.rename_group(
                group_id,
                name=name,
                expected_revision=expected_revision,
                now=datetime.now(UTC),
            )

            if group is None:
                raise WorkspaceError(WorkspaceCode.CONFLICT)

            return group

    async def delete_group(
        self,
        group_id: UUID,
        *,
        expected_revision: int,
    ) -> None:
        """删除分组，保留全部工作区并推进成员版本。"""
        check_id(group_id)
        check_revision(expected_revision)

        async with repository_transaction(
            self._database,
            WorkspaceRepository,
            final_write=True,
        ) as repo:
            deleted = await repo.delete_group(
                group_id,
                expected_revision=expected_revision,
                now=datetime.now(UTC),
            )

            if not deleted:
                # 可能已有部分成员解除关联，必须在退出事务前抛错。
                raise WorkspaceError(WorkspaceCode.CONFLICT)

    async def create(
        self,
        config: WorkspaceInput,
    ) -> WorkspaceInfo:
        """创建工作区，回收站中的同主目录工作区需要显式恢复。"""
        _check_config(config)

        if config.root_path is not None:
            config = await asyncio.to_thread(
                normalize_directories,
                config,
            )

        async with repository_transaction(
            self._database,
            WorkspaceRepository,
            final_write=True,
            translate=_translate_write_config,
        ) as repo:
            return await repo.add(
                uuid7(),
                config=config,
                now=datetime.now(UTC),
            )

    async def get(self, workspace_id: UUID) -> WorkspaceInfo:
        """返回完整快照，即使目录已离线也可查询。"""
        check_id(workspace_id)

        async with repository_transaction(
            self._database,
            WorkspaceRepository,
        ) as repo:
            info = await repo.get(workspace_id)

        if info is None:
            raise WorkspaceError(WorkspaceCode.NOT_FOUND)

        return info

    async def list_workspaces(
        self,
        *,
        view: WorkspaceView = "active",
        group_id: UUID | None = None,
        ungrouped: bool = False,
        offset: int = 0,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> WorkspacePage:
        """默认查询所有活动工作区，ungrouped=True 仅查未分组工作区。"""
        _check_limit(limit)

        if type(offset) is not int or not 0 <= offset <= MAX_PAGE_OFFSET:
            raise WorkspaceValidationError(WorkspaceCode.INVALID)

        if view not in WORKSPACE_VIEWS or type(ungrouped) is not bool:
            raise WorkspaceValidationError(WorkspaceCode.INVALID)

        if group_id is not None:
            check_id(group_id)

            if ungrouped:
                raise WorkspaceValidationError(WorkspaceCode.INVALID)

        async with repository_transaction(
            self._database,
            WorkspaceRepository,
        ) as repo:
            return await repo.list_workspaces(
                view=view,
                group_id=group_id,
                ungrouped=ungrouped,
                offset=offset,
                limit=limit,
            )

    async def update(
        self,
        workspace_id: UUID,
        *,
        config: WorkspaceInput,
        expected_revision: int,
    ) -> WorkspaceInfo:
        """整体替换配置，只在目录变化时访问文件系统。"""
        _check_config(config)

        current = await self._snapshot(
            workspace_id,
            expected_revision,
        )

        previous = current.config

        directories_changed = (
            config.root_path != previous.root_path or config.additional_paths != previous.additional_paths
        )

        if directories_changed and config.root_path is not None:
            config = await asyncio.to_thread(normalize_directories, config)

        updated = replace(
            current,
            config=config,
            updated_at=datetime.now(UTC),
        )

        return await self._save(updated)

    async def change_state(
        self,
        workspace_id: UUID,
        *,
        action: WorkspaceAction,
        expected_revision: int,
    ) -> WorkspaceInfo:
        """调整工作区状态，恢复时保留原归档和置顶信息。"""
        if action not in WORKSPACE_ACTIONS:
            raise WorkspaceValidationError(WorkspaceCode.INVALID)

        restoring = action == "restore"

        current = await self._snapshot(
            workspace_id,
            expected_revision,
            restoring=restoring,
        )

        now = datetime.now(UTC)

        match action:
            case "pin" | "unpin":
                updated = replace(
                    current,
                    pinned_at=now if action == "pin" else None,
                    updated_at=now,
                )

            case "archive" | "unarchive":
                updated = replace(
                    current,
                    archived_at=now if action == "archive" else None,
                    updated_at=now,
                )

            case "delete" | "restore":
                updated = replace(
                    current,
                    deleted_at=now if action == "delete" else None,
                    updated_at=now,
                )

            case _:
                raise WorkspaceValidationError(WorkspaceCode.INVALID)

        return await self._save(
            updated,
            restoring=restoring,
        )

    async def _snapshot(
        self,
        workspace_id: UUID,
        expected_revision: int,
        *,
        restoring: bool = False,
    ) -> WorkspaceInfo:
        check_revision(expected_revision)

        current = await self.get(workspace_id)

        deleted = current.deleted_at is not None

        if current.revision != expected_revision or deleted != restoring:
            raise WorkspaceError(WorkspaceCode.CONFLICT)

        return current

    async def _save(
        self,
        info: WorkspaceInfo,
        *,
        restoring: bool = False,
    ) -> WorkspaceInfo:
        """根据原始版本执行条件更新。"""
        async with repository_transaction(
            self._database,
            WorkspaceRepository,
            final_write=True,
            translate=_translate_write_config,
        ) as repo:
            saved = await repo.update(
                info,
                restoring=restoring,
            )

            if saved is None:
                raise WorkspaceError(
                    WorkspaceCode.CONFLICT,
                )

            return saved
