"""在调用方的事务中维护工作区和分组。"""

from dataclasses import asdict
from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.storage.codes import DatabaseCode
from app.storage.engine import SQLITE_BEGIN_IMMEDIATE
from app.storage.errors import DatabaseOperationError
from app.workspace.codes import WorkspaceCode
from app.workspace.errors import WorkspaceValidationError
from app.workspace.persistence.models import Workspace, WorkspaceGroup
from app.workspace.types import GroupInfo, WorkspaceInfo, WorkspaceInput, WorkspacePage, WorkspaceView


def _group(row: WorkspaceGroup) -> GroupInfo:
    return GroupInfo(row.id, row.name, row.created_at, row.updated_at)


def _workspace(row: Workspace) -> WorkspaceInfo:
    try:
        if not isinstance(row.additional_paths, list):
            raise WorkspaceValidationError(WorkspaceCode.PATH)

        config = WorkspaceInput(
            name=row.name,
            group_id=row.group_id,
            root_path=row.root_path,
            additional_paths=tuple(row.additional_paths),
        )
    except WorkspaceValidationError as exc:
        raise DatabaseOperationError(
            DatabaseCode.OPERATION_FAILED,
            detail="工作区存储配置无效",
        ) from exc

    return WorkspaceInfo(
        row.id,
        config,
        row.pinned_at,
        row.archived_at,
        row.deleted_at,
        row.created_at,
        row.updated_at,
    )


class WorkspaceRepository:
    """负责分组和工作区的查询、条件写入，不提交事务。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add_group(
        self,
        group_id: UUID,
        name: str,
        now: datetime,
    ) -> GroupInfo:
        """创建一级分组。"""
        stmt = (
            insert(WorkspaceGroup)
            .values(
                id=group_id,
                name=name,
                created_at=now,
                updated_at=now,
            )
            .returning(WorkspaceGroup)
        )

        return _group((await self._session.scalars(stmt)).one())

    async def list_groups(
        self,
        after_id: UUID | None,
        limit: int,
    ) -> tuple[GroupInfo, ...]:
        """按 ID 升序列出分组。"""
        stmt = select(WorkspaceGroup).order_by(WorkspaceGroup.id).limit(limit)

        if after_id is not None:
            stmt = stmt.where(WorkspaceGroup.id > after_id)

        return tuple(_group(row) for row in await self._session.scalars(stmt))

    async def rename_group(
        self,
        group_id: UUID,
        name: str,
        expected: datetime,
        now: datetime,
    ) -> GroupInfo | None:
        """按版本重命名分组。"""
        stmt = (
            update(WorkspaceGroup)
            .where(
                WorkspaceGroup.id == group_id,
                WorkspaceGroup.updated_at == expected,
            )
            .values(name=name, updated_at=now)
            .returning(WorkspaceGroup)
        )

        row = await self._session.scalar(stmt)

        return _group(row) if row is not None else None

    async def delete_group(
        self,
        group_id: UUID,
        expected: datetime,
        now: datetime,
    ) -> bool:
        """解除所有关联并推进项目版本。任一步冲突由服务层抛错回滚。"""
        # SQLite 在首次读取前获取写锁，避免并发事务从读锁升级为写锁时发生冲突。
        if self._session.get_bind().dialect.name == "sqlite":
            await self._session.connection(
                execution_options={SQLITE_BEGIN_IMMEDIATE: True},
            )

        target = (
            select(WorkspaceGroup.id)
            .where(
                WorkspaceGroup.id == group_id,
                WorkspaceGroup.updated_at == expected,
            )
            .with_for_update()
        )

        if await self._session.scalar(target) is None:
            return False

        # SET NULL 本身不会推进 updated_at。若时间回拨，拒绝覆盖更新的版本。
        await self._session.execute(
            update(Workspace)
            .where(
                Workspace.group_id == group_id,
                Workspace.updated_at < now,
            )
            .values(group_id=None, updated_at=now)
        )

        remaining = select(Workspace.id).where(Workspace.group_id == group_id).limit(1)

        if await self._session.scalar(remaining) is not None:
            return False

        stmt = (
            delete(WorkspaceGroup)
            .where(
                WorkspaceGroup.id == group_id,
                WorkspaceGroup.updated_at == expected,
            )
            .returning(WorkspaceGroup.id)
        )

        return await self._session.scalar(stmt) is not None

    async def add(
        self,
        workspace_id: UUID,
        config: WorkspaceInput,
        now: datetime,
    ) -> WorkspaceInfo:
        """创建工作区，SQLAlchemy JSON 将目录元组保存为数组。"""
        stmt = (
            insert(Workspace)
            .values(
                id=workspace_id,
                created_at=now,
                updated_at=now,
                **asdict(config),
            )
            .returning(Workspace)
        )

        return _workspace((await self._session.scalars(stmt)).one())

    async def get(self, workspace_id: UUID) -> WorkspaceInfo | None:
        """按 ID 查询，包含回收站中的记录。"""
        row = await self._session.get(Workspace, workspace_id)

        return _workspace(row) if row is not None else None

    async def list_workspaces(
        self,
        view: WorkspaceView,
        group_id: UUID | None,
        ungrouped: bool,
        offset: int,
        limit: int,
    ) -> WorkspacePage:
        """分开显示活动、归档和已删除项目，置顶在前。"""
        stmt = select(Workspace)

        if view == "deleted":
            stmt = stmt.where(Workspace.deleted_at.is_not(None))
        else:
            archived = Workspace.archived_at

            stmt = stmt.where(
                Workspace.deleted_at.is_(None),
                archived.is_(None) if view == "active" else archived.is_not(None),
            )

        if group_id is not None or ungrouped:
            stmt = stmt.where(Workspace.group_id == group_id)

        stmt = (
            stmt.order_by(
                Workspace.pinned_at.desc().nulls_last(),
                Workspace.id,
            )
            .offset(offset)
            .limit(limit + 1)
        )

        rows = (await self._session.scalars(stmt)).all()

        return WorkspacePage(
            tuple(_workspace(row) for row in rows[:limit]),
            offset + limit if len(rows) > limit else None,
        )

    async def update(
        self,
        info: WorkspaceInfo,
        expected: datetime,
        *,
        restoring: bool = False,
    ) -> WorkspaceInfo | None:
        """按版本替换快照，只有恢复操作能修改已删除记录。"""
        state = Workspace.deleted_at.is_not(None) if restoring else Workspace.deleted_at.is_(None)

        stmt = (
            update(Workspace)
            .where(
                Workspace.id == info.id,
                Workspace.updated_at == expected,
                state,
            )
            .values(
                **asdict(info.config),
                pinned_at=info.pinned_at,
                archived_at=info.archived_at,
                deleted_at=info.deleted_at,
                updated_at=info.updated_at,
            )
            .returning(Workspace)
        )

        row = await self._session.scalar(stmt)

        return _workspace(row) if row is not None else None
