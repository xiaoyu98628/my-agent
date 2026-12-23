"""在当前事务内读写供应商，返回与 ORM 会话无关的配置快照。"""

from dataclasses import asdict
from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.model_provider.errors import ProviderValidationError
from app.model_provider.persistence.models import Provider
from app.model_provider.types import ProviderInfo, ProviderInput, ProviderPage
from app.storage.codes import DatabaseCode
from app.storage.errors import DatabaseOperationError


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

    return ProviderInfo(row.id, config, row.created_at, row.updated_at)


class ProviderRepository:
    """每个操作使用调用方提供的 Session，不负责提交。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, provider_id: UUID, config: ProviderInput, now: datetime) -> ProviderInfo:
        """创建连接并返回本次写入的快照。"""
        stmt = (
            insert(Provider)
            .values(id=provider_id, created_at=now, updated_at=now, **asdict(config))
            .returning(Provider)
        )

        return provider_info((await self._session.scalars(stmt)).one())

    async def get(self, provider_id: UUID) -> ProviderInfo | None:
        """按主键查询供应商，不加载凭据。"""
        row = await self._session.get(Provider, provider_id)

        return provider_info(row) if row is not None else None

    async def list_after(self, after_id: UUID | None, limit: int) -> ProviderPage:
        """按 ID 读取一页，只校验实际返回的配置。"""
        stmt = select(Provider).order_by(Provider.id).limit(limit + 1)

        if after_id is not None:
            stmt = stmt.where(Provider.id > after_id)

        rows = (await self._session.scalars(stmt)).all()
        items = tuple(provider_info(row) for row in rows[:limit])

        return ProviderPage(items, items[-1].id if len(rows) > limit else None)

    async def update(
        self, provider_id: UUID, config: ProviderInput, expected: datetime, updated_at: datetime
    ) -> ProviderInfo | None:
        """同一条 SQL 检查版本并替换配置。"""
        stmt = (
            update(Provider)
            .where(Provider.id == provider_id, Provider.updated_at == expected)
            .values(updated_at=updated_at, **asdict(config))
            .returning(Provider)
        )

        row = await self._session.scalar(stmt)

        return provider_info(row) if row is not None else None

    async def delete(self, provider_id: UUID, expected: datetime) -> bool:
        """仅删除版本仍匹配的记录，由外键阻止删除已被引用的供应商。"""
        stmt = (
            delete(Provider).where(Provider.id == provider_id, Provider.updated_at == expected).returning(Provider.id)
        )

        return await self._session.scalar(stmt) is not None
