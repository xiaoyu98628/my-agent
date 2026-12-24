"""在调用方的事务中维护工作区和分组，所有版本递增均由数据库完成。"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.storage.codes import DatabaseCode
from app.storage.engine import SQLITE_BEGIN_IMMEDIATE
from app.storage.errors import DatabaseOperationError
from app.storage.orm.reading import reading_rows
from app.storage.versioning import MAX_REVISION
from app.workspace.codes import WorkspaceCode
from app.workspace.errors import WorkspaceValidationError
from app.workspace.persistence.models import Workspace, WorkspaceGroup
from app.workspace.types import (
    GroupInfo,
    WorkspaceInfo,
    WorkspaceInput,
    WorkspacePage,
    WorkspaceView,
    check_name,
)


def _group(row: WorkspaceGroup) -> GroupInfo:
    try:
        check_name(row.name)

    except WorkspaceValidationError as exc:
        raise DatabaseOperationError(
            DatabaseCode.OPERATION_FAILED,
            detail="工作区分组存储数据无效",
        ) from exc

    return GroupInfo(
        id=row.id,
        name=row.name,
        created_at=row.created_at,
        updated_at=row.updated_at,
        revision=row.revision,
    )


def _fields(config: WorkspaceInput) -> dict[str, object]:
    return {
        "name": config.name,
        "group_id": config.group_id,
        "root_path": config.root_path,
        "additional_paths": list(config.additional_paths),
    }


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
        id=row.id,
        config=config,
        pinned_at=row.pinned_at,
        archived_at=row.archived_at,
        deleted_at=row.deleted_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
        revision=row.revision,
    )


class WorkspaceRepository:
    """负责分组和工作区的查询、条件写入，不提交事务。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add_group(
        self,
        group_id: UUID,
        *,
        name: str,
        now: datetime,
    ) -> GroupInfo:
        """创建一级分组，使用数据库分配的初始版本。"""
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

        with reading_rows("工作区分组"):
            row = (await self._session.scalars(stmt)).one()

        return _group(row)

    async def list_groups(
        self,
        *,
        after_id: UUID | None,
        limit: int,
    ) -> tuple[GroupInfo, ...]:
        """按 ID 升序列出分组。"""
        stmt = select(WorkspaceGroup).order_by(WorkspaceGroup.id).limit(limit)

        if after_id is not None:
            stmt = stmt.where(WorkspaceGroup.id > after_id)

        with reading_rows("工作区分组"):
            rows = (await self._session.scalars(stmt)).all()

        return tuple(_group(row) for row in rows)

    async def rename_group(
        self,
        group_id: UUID,
        *,
        name: str,
        expected_revision: int,
        now: datetime,
    ) -> GroupInfo | None:
        """仅重命名版本仍匹配且可递增的分组。"""
        stmt = (
            update(WorkspaceGroup)
            .where(
                WorkspaceGroup.id == group_id,
                WorkspaceGroup.revision == expected_revision,
                WorkspaceGroup.revision < MAX_REVISION,
            )
            .values(
                name=name,
                updated_at=now,
                revision=WorkspaceGroup.revision + 1,
            )
            .returning(WorkspaceGroup)
        )

        with reading_rows("工作区分组"):
            row = await self._session.scalar(stmt)

        return _group(row) if row is not None else None

    async def delete_group(
        self,
        group_id: UUID,
        *,
        expected_revision: int,
        now: datetime,
    ) -> bool:
        """解除全部关联后删除分组。返回 False 时调用方必须回滚整个事务。"""
        # SQLite 必须在首次读取前取得写锁。PostgreSQL 通过分组行锁阻止新的外键引用。
        if self._session.get_bind().dialect.name == "sqlite":
            await self._session.connection(
                execution_options={SQLITE_BEGIN_IMMEDIATE: True},
            )

        target = (
            select(WorkspaceGroup.id)
            .where(
                WorkspaceGroup.id == group_id,
                WorkspaceGroup.revision == expected_revision,
            )
            .with_for_update()
        )

        if await self._session.scalar(target) is None:
            return False

        # 外键的 SET NULL 不会推进成员版本，必须显式处理归档和回收站中的记录。
        detach = (
            update(Workspace)
            .where(
                Workspace.group_id == group_id,
                Workspace.revision < MAX_REVISION,
            )
            .values(
                group_id=None,
                updated_at=now,
                revision=Workspace.revision + 1,
            )
        )

        await self._session.execute(detach)

        # 有成员无法递增版本时禁止继续删除，避免外键替我们悄悄解除关联。
        remaining = select(Workspace.id).where(Workspace.group_id == group_id).limit(1)

        if await self._session.scalar(remaining) is not None:
            return False

        stmt = (
            delete(WorkspaceGroup)
            .where(
                WorkspaceGroup.id == group_id,
                WorkspaceGroup.revision == expected_revision,
            )
            .returning(WorkspaceGroup.id)
        )

        return await self._session.scalar(stmt) is not None

    async def add(
        self,
        workspace_id: UUID,
        *,
        config: WorkspaceInput,
        now: datetime,
    ) -> WorkspaceInfo:
        """创建工作区并返回数据库写入的完整快照。"""
        stmt = (
            insert(Workspace)
            .values(
                id=workspace_id,
                created_at=now,
                updated_at=now,
                **_fields(config),
            )
            .returning(Workspace)
        )

        with reading_rows("工作区"):
            row = (await self._session.scalars(stmt)).one()

        return _workspace(row)

    async def get(self, workspace_id: UUID) -> WorkspaceInfo | None:
        """按 ID 查询，包含回收站中的记录。"""
        with reading_rows("工作区"):
            row = await self._session.get(Workspace, workspace_id)

        return _workspace(row) if row is not None else None

    async def list_workspaces(
        self,
        *,
        view: WorkspaceView,
        group_id: UUID | None,
        ungrouped: bool,
        offset: int,
        limit: int,
    ) -> WorkspacePage:
        """按置顶时间降序、ID 升序分页，只解析当前页的工作区。"""
        ids = select(Workspace.id)

        if view == "deleted":
            ids = ids.where(Workspace.deleted_at.is_not(None))

        else:
            archived = Workspace.archived_at

            ids = ids.where(
                Workspace.deleted_at.is_(None),
                archived.is_(None) if view == "active" else archived.is_not(None),
            )

        if group_id is not None or ungrouped:
            ids = ids.where(Workspace.group_id == group_id)

        # 额外一行只参与计数。外层先计算窗口，再限制返回行数，避免 ORM 解析下一页的 JSON。
        order = (
            Workspace.pinned_at.desc().nulls_last(),
            Workspace.id,
        )

        candidates = ids.order_by(*order).offset(offset).limit(limit + 1).subquery()

        stmt = (
            select(Workspace, func.count().over())
            .join(candidates, Workspace.id == candidates.c.id)
            .order_by(*order)
            .limit(limit)
        )

        with reading_rows("工作区"):
            rows = (await self._session.execute(stmt)).all()

        if not rows:
            return WorkspacePage(items=(), next_offset=None)

        _, candidate_count = rows[0]

        return WorkspacePage(
            items=tuple(_workspace(row) for row, _ in rows),
            next_offset=offset + limit if candidate_count > limit else None,
        )

    async def update(
        self,
        info: WorkspaceInfo,
        *,
        restoring: bool = False,
    ) -> WorkspaceInfo | None:
        """info 携带修改前的版本。仅恢复操作可以修改已删除记录。"""
        state = Workspace.deleted_at.is_not(None) if restoring else Workspace.deleted_at.is_(None)

        stmt = (
            update(Workspace)
            .where(
                Workspace.id == info.id,
                Workspace.revision == info.revision,
                Workspace.revision < MAX_REVISION,
                state,
            )
            .values(
                **_fields(info.config),
                pinned_at=info.pinned_at,
                archived_at=info.archived_at,
                deleted_at=info.deleted_at,
                updated_at=info.updated_at,
                revision=Workspace.revision + 1,
            )
            .returning(Workspace)
        )

        with reading_rows("工作区"):
            row = await self._session.scalar(stmt)

        return _workspace(row) if row is not None else None
