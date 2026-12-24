"""在当前事务内读写供应商，返回与 ORM 会话无关的配置快照。"""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.model_provider.errors import ProviderValidationError
from app.model_provider.persistence.models import Provider
from app.model_provider.types import ProviderInfo, ProviderInput, ProviderPage
from app.storage.codes import DatabaseCode
from app.storage.errors import DatabaseOperationError
from app.storage.versioning import MAX_REVISION


@contextmanager
def _read_provider_rows() -> Generator[None]:
    """将 ORM 读取标识、时间等字段时的解码异常限制在存储层。"""
    try:
        yield
    except (TypeError, ValueError, OverflowError) as exc:
        raise DatabaseOperationError(
            DatabaseCode.OPERATION_FAILED,
            detail="供应商存储配置无效",
        ) from exc


def provider_info(row: Provider) -> ProviderInfo:
    """将供应商记录还原为经过校验的配置快照。"""
    try:
        config = ProviderInput(
            name=row.name,
            protocol=row.protocol,
            base_url=row.base_url,
            auth_type=row.auth_type,
            credential_id=row.credential_id,
            enabled=row.enabled,
        )
    except ProviderValidationError as exc:
        raise DatabaseOperationError(DatabaseCode.OPERATION_FAILED, detail="供应商存储配置无效") from exc

    return ProviderInfo(
        id=row.id,
        config=config,
        created_at=row.created_at,
        updated_at=row.updated_at,
        revision=row.revision,
    )


class ProviderRepository:
    """每个操作使用调用方提供的 Session，不负责提交。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(
        self,
        provider_id: UUID,
        *,
        config: ProviderInput,
        now: datetime,
    ) -> ProviderInfo:
        """创建连接并返回本次写入的快照。"""
        stmt = (
            insert(Provider)
            .values(id=provider_id, created_at=now, updated_at=now, **asdict(config))
            .returning(Provider)
        )

        with _read_provider_rows():
            row = (await self._session.scalars(stmt)).one()

        return provider_info(row)

    async def get(self, provider_id: UUID) -> ProviderInfo | None:
        """按主键查询供应商，不加载凭据。"""
        with _read_provider_rows():
            row = await self._session.get(Provider, provider_id)

        return provider_info(row) if row is not None else None

    async def list_after(self, *, after_id: UUID | None, limit: int) -> ProviderPage:
        """按 ID 读取一页，只校验实际返回的配置。"""
        ids = select(Provider.id)

        if after_id is not None:
            ids = ids.where(Provider.id > after_id)

        # 额外一行只参与计数，损坏的凭据标识等字段留到本页真正读取时再解码。
        page = ids.order_by(Provider.id).limit(limit + 1).subquery()
        stmt = (
            select(Provider, func.count().over())
            .join(page, page.c.id == Provider.id)
            .order_by(Provider.id)
            .limit(limit)
        )

        with _read_provider_rows():
            rows = (await self._session.execute(stmt)).all()

        items = tuple(provider_info(row) for row, _ in rows)
        more = bool(rows) and rows[0][1] > limit

        return ProviderPage(
            items=items,
            next_after_id=items[-1].id if more else None,
        )

    async def update(
        self,
        provider_id: UUID,
        *,
        config: ProviderInput,
        expected_revision: int,
        now: datetime,
    ) -> ProviderInfo | None:
        """同一条 SQL 检查版本并替换配置。"""
        stmt = (
            update(Provider)
            .where(
                Provider.id == provider_id,
                Provider.revision == expected_revision,
                Provider.revision < MAX_REVISION,
            )
            .values(
                **asdict(config),
                updated_at=now,
                revision=Provider.revision + 1,
            )
            .returning(Provider)
        )

        with _read_provider_rows():
            row = await self._session.scalar(stmt)

        return provider_info(row) if row is not None else None

    async def delete(self, provider_id: UUID, *, expected_revision: int) -> bool:
        """按版本删除供应商，由外键保护模型引用。"""
        stmt = (
            delete(Provider)
            .where(
                Provider.id == provider_id,
                Provider.revision == expected_revision,
            )
            .returning(Provider.id)
        )

        return await self._session.scalar(stmt) is not None
