"""管理工作区和一级分组，目录检查在数据库事务之外执行。"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid7

from app.storage.database import Database
from app.storage.errors import DatabaseConstraintError
from app.workspace.codes import WorkspaceCode
from app.workspace.errors import WorkspaceError, WorkspaceValidationError
from app.workspace.paths import normalize_directories
from app.workspace.persistence.constraints import workspace_constraint
from app.workspace.persistence.repository import WorkspaceRepository
from app.workspace.types import (
    GroupInfo,
    WorkspaceAction,
    WorkspaceInfo,
    WorkspaceInput,
    WorkspacePage,
    WorkspaceView,
    check_id,
    check_name,
)


def _versions(expected: datetime) -> tuple[datetime, datetime]:
    if not isinstance(expected, datetime) or expected.utcoffset() is None:
        raise WorkspaceValidationError(WorkspaceCode.INVALID)

    try:
        expected = expected.astimezone(UTC)

        return expected, max(
            datetime.now(UTC),
            expected + timedelta(microseconds=1),
        )
    except OverflowError:
        raise WorkspaceValidationError(WorkspaceCode.INVALID) from None


def _check_limit(limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= 200:
        raise WorkspaceValidationError(WorkspaceCode.INVALID)


class WorkspaceService:
    """管理项目及其目录元数据，不移动文件，也不授予工具访问权限。"""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def create_group(self, name: str) -> GroupInfo:
        """创建一级分组。"""
        check_name(name)

        async with self._database.transaction() as session:
            return await WorkspaceRepository(session).add_group(
                uuid7(),
                name,
                datetime.now(UTC),
            )

    async def list_groups(
        self,
        *,
        after_id: UUID | None = None,
        limit: int = 100,
    ) -> tuple[GroupInfo, ...]:
        """按 ID 升序查询分组，用本页最后一个 ID 继续。"""
        _check_limit(limit)

        if after_id is not None:
            check_id(after_id)

        async with self._database.transaction() as session:
            return await WorkspaceRepository(session).list_groups(after_id, limit)

    async def rename_group(
        self,
        group_id: UUID,
        *,
        name: str,
        expected_updated_at: datetime,
    ) -> GroupInfo:
        """按版本修改名称。"""
        check_id(group_id)
        check_name(name)

        expected, now = _versions(expected_updated_at)

        async with self._database.transaction() as session:
            group = await WorkspaceRepository(session).rename_group(
                group_id,
                name,
                expected,
                now,
            )

            if group is None:
                raise WorkspaceError(WorkspaceCode.CONFLICT)

            return group

    async def delete_group(
        self,
        group_id: UUID,
        *,
        expected_updated_at: datetime,
    ) -> None:
        """保留分组下所有项目，包括已归档和已删除项目。"""
        check_id(group_id)

        expected, now = _versions(expected_updated_at)

        async with self._database.transaction() as session:
            if not await WorkspaceRepository(session).delete_group(group_id, expected, now):
                raise WorkspaceError(WorkspaceCode.CONFLICT)

    async def create(self, config: WorkspaceInput) -> WorkspaceInfo:
        """创建工作区，回收站中的同主目录项目需要显式恢复。"""
        config = await asyncio.to_thread(normalize_directories, config)

        async with self._writer() as repo:
            return await repo.add(uuid7(), config, datetime.now(UTC))

    async def get(self, workspace_id: UUID) -> WorkspaceInfo:
        """返回完整快照，即使目录已离线也可查询。"""
        check_id(workspace_id)

        async with self._database.transaction() as session:
            info = await WorkspaceRepository(session).get(workspace_id)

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
        limit: int = 100,
    ) -> WorkspacePage:
        """默认查询所有活动项目，ungrouped=True 仅查未分组项目。"""
        _check_limit(limit)

        if type(offset) is not int or not 0 <= offset <= 2**63 - 1:
            raise WorkspaceValidationError(WorkspaceCode.INVALID)

        if view not in ("active", "archived", "deleted") or type(ungrouped) is not bool:
            raise WorkspaceValidationError(WorkspaceCode.INVALID)

        if group_id is not None:
            check_id(group_id)

            if ungrouped:
                raise WorkspaceValidationError(WorkspaceCode.INVALID)

        async with self._database.transaction() as session:
            return await WorkspaceRepository(session).list_workspaces(
                view,
                group_id,
                ungrouped,
                offset,
                limit,
            )

    async def update(
        self,
        workspace_id: UUID,
        *,
        config: WorkspaceInput,
        expected_updated_at: datetime,
    ) -> WorkspaceInfo:
        """整体替换配置。切换主目录时同时传入新的附加目录列表。"""
        old, now = await self._snapshot(workspace_id, expected_updated_at)

        if (config.root_path, config.additional_paths) != (old.config.root_path, old.config.additional_paths):
            config = await asyncio.to_thread(normalize_directories, config)

        return await self._save(
            replace(old, config=config, updated_at=now),
            old.updated_at,
        )

    async def change_state(
        self,
        workspace_id: UUID,
        *,
        action: WorkspaceAction,
        expected_updated_at: datetime,
    ) -> WorkspaceInfo:
        """置顶、归档、软删除及对应的逆操作，恢复时保留原归档和置顶状态。"""
        restoring = action == "restore"

        old, now = await self._snapshot(
            workspace_id,
            expected_updated_at,
            restoring=restoring,
        )

        match action:
            case "pin" | "unpin":
                info = replace(old, pinned_at=now if action == "pin" else None)

            case "archive" | "unarchive":
                info = replace(old, archived_at=now if action == "archive" else None)

            case "delete" | "restore":
                info = replace(old, deleted_at=now if action == "delete" else None)

            case _:
                raise WorkspaceValidationError(WorkspaceCode.INVALID)

        return await self._save(
            replace(info, updated_at=now),
            old.updated_at,
            restoring=restoring,
        )

    async def _snapshot(
        self,
        workspace_id: UUID,
        expected_updated_at: datetime,
        *,
        restoring: bool = False,
    ) -> tuple[WorkspaceInfo, datetime]:
        expected, now = _versions(expected_updated_at)

        old = await self.get(workspace_id)

        if old.updated_at != expected or (old.deleted_at is not None) != restoring:
            raise WorkspaceError(WorkspaceCode.CONFLICT)

        return old, now

    async def _save(
        self,
        info: WorkspaceInfo,
        expected: datetime,
        *,
        restoring: bool = False,
    ) -> WorkspaceInfo:
        # 快照读取与写入之间可能有其他编辑，最终以数据库条件更新为准。
        async with self._writer() as repo:
            saved = await repo.update(info, expected, restoring=restoring)

            if saved is None:
                raise WorkspaceError(WorkspaceCode.CONFLICT)

            return saved

    @asynccontextmanager
    async def _writer(self) -> AsyncGenerator[WorkspaceRepository]:
        try:
            async with self._database.transaction() as session:
                yield WorkspaceRepository(session)

        except DatabaseConstraintError as exc:
            code = workspace_constraint(exc)

            if code is None:
                raise

            raise WorkspaceError(code) from exc
