"""在当前事务内读写模型配置，负责 JSON 转换和可选模型筛选。"""

from datetime import datetime
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.model_provider.capabilities import ModelCapabilities
from app.model_provider.errors import ModelValidationError
from app.model_provider.model_types import ModelInfo, ModelInput, ModelPage
from app.model_provider.parameters import ModelParameters
from app.model_provider.persistence.models import Model, Provider
from app.model_provider.persistence.repository import provider_info
from app.model_provider.types import ProviderInfo
from app.storage.codes import DatabaseCode
from app.storage.errors import DatabaseOperationError


def _fields(config: ModelInput) -> dict[str, object]:
    caps = config.capabilities
    params = config.default_parameters

    return {
        "provider_id": config.provider_id,
        "remote_model_id": config.remote_model_id,
        "display_name": config.display_name,
        "enabled": config.enabled,
        "context_window": config.context_window,
        "max_output_tokens": config.max_output_tokens,
        "capabilities": caps.model_dump(mode="json", exclude_none=True) if caps is not None else None,
        # 区分未提供的参数与显式清空的参数，保留 0、空数组和 null。
        "default_parameters": params.model_dump(mode="json", exclude_unset=True) if params is not None else None,
    }


def _info(row: Model) -> ModelInfo:
    caps = row.capabilities
    params = row.default_parameters
    try:
        config = ModelInput(
            provider_id=row.provider_id,
            remote_model_id=row.remote_model_id,
            display_name=row.display_name,
            enabled=row.enabled,
            context_window=row.context_window,
            max_output_tokens=row.max_output_tokens,
            capabilities=ModelCapabilities.model_validate(caps) if caps is not None else None,
            default_parameters=ModelParameters.model_validate(params) if params is not None else None,
        )
    except (ValidationError, ModelValidationError) as exc:
        raise DatabaseOperationError(DatabaseCode.OPERATION_FAILED, detail="模型存储配置无效") from exc

    return ModelInfo(row.id, config, row.created_at, row.updated_at)


class ModelRepository:
    """每次使用调用方提供的 Session，不自行提交。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, model_id: UUID, config: ModelInput, now: datetime) -> ModelInfo:
        """创建模型并返回写入后的快照。"""
        stmt = insert(Model).values(id=model_id, created_at=now, updated_at=now, **_fields(config)).returning(Model)
        return _info((await self._session.scalars(stmt)).one())

    async def get(self, model_id: UUID) -> ModelInfo | None:
        """按主键查询，包含已停用的模型。"""
        row = await self._session.get(Model, model_id)
        return _info(row) if row is not None else None

    async def load_runtime(
        self,
        model_id: UUID,
    ) -> tuple[ModelInfo, ProviderInfo | None] | None:
        """一次读取模型及其供应商，不查询凭据内容。"""
        stmt = select(Model, Provider).outerjoin(Provider, Provider.id == Model.provider_id).where(Model.id == model_id)

        row = (await self._session.execute(stmt)).one_or_none()

        if row is None:
            return None

        model, provider = row

        return _info(model), provider_info(provider) if provider is not None else None

    async def runtime_is_current(
        self,
        model: ModelInfo,
        provider: ProviderInfo,
    ) -> bool:
        """只复查关联和版本，避免再次加载 JSON。"""
        stmt = (
            select(Model.id)
            .join(Provider, Provider.id == Model.provider_id)
            .where(
                Model.id == model.id,
                Model.updated_at == model.updated_at,
                Provider.id == provider.id,
                Provider.updated_at == provider.updated_at,
            )
        )

        return await self._session.scalar(stmt) is not None

    async def list_after(
        self, *, provider_id: UUID | None, selectable_only: bool, after_id: UUID | None, limit: int
    ) -> ModelPage:
        """先过滤再分页，只有模型和供应商都启用时才可选。"""
        ids = select(Model.id)
        if provider_id is not None:
            ids = ids.where(Model.provider_id == provider_id)
        if selectable_only:
            ids = ids.join(Provider, Provider.id == Model.provider_id).where(
                Model.enabled.is_(True), Provider.enabled.is_(True)
            )
        if after_id is not None:
            ids = ids.where(Model.id > after_id)

        # 只多取一个 ID。窗口计数最多覆盖 limit + 1 行，下一页的 JSON 不进入当前页。
        page = ids.order_by(Model.id).limit(limit + 1).subquery()
        stmt = select(Model, func.count().over()).join(page, page.c.id == Model.id).order_by(Model.id).limit(limit)
        rows = (await self._session.execute(stmt)).all()
        items = tuple(_info(row) for row, _ in rows)
        more = bool(rows) and rows[0][1] > limit
        return ModelPage(items, items[-1].id if more else None)

    async def update(
        self, model_id: UUID, config: ModelInput, expected: datetime, updated_at: datetime
    ) -> ModelInfo | None:
        """按版本完整替换配置，包括需要清空的可选字段。"""
        return await self._update(model_id, expected, updated_at, _fields(config))

    async def set_enabled(
        self, model_id: UUID, enabled: bool, expected: datetime, updated_at: datetime
    ) -> ModelInfo | None:
        """仅修改启用状态和更新时间。"""
        return await self._update(model_id, expected, updated_at, {"enabled": enabled})

    async def _update(
        self, model_id: UUID, expected: datetime, updated_at: datetime, values: dict[str, object]
    ) -> ModelInfo | None:
        stmt = (
            update(Model)
            .where(Model.id == model_id, Model.updated_at == expected)
            .values(updated_at=updated_at, **values)
            .returning(Model)
        )
        row = await self._session.scalar(stmt)
        return _info(row) if row is not None else None

    async def delete(self, model_id: UUID, expected: datetime) -> bool:
        """仅删除版本匹配的模型，不删除供应商或凭据。"""
        stmt = delete(Model).where(Model.id == model_id, Model.updated_at == expected).returning(Model.id)
        return await self._session.scalar(stmt) is not None
