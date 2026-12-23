"""管理模型配置，仅在解析单次调用配置时读取凭据。"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from json import JSONDecodeError
from uuid import UUID, uuid7

from app.credentials.service import CredentialService
from app.model_provider.codes import ModelCode
from app.model_provider.errors import ModelError, ModelValidationError
from app.model_provider.model_types import ModelInfo, ModelInput, ModelPage, ModelRuntimeConfig
from app.model_provider.parameters import ModelParameters
from app.model_provider.persistence.constraints import model_constraint
from app.model_provider.persistence.model_repository import ModelRepository
from app.storage.codes import DatabaseCode
from app.storage.database import Database
from app.storage.errors import DatabaseConstraintError, DatabaseOperationError


def _check_id(value: UUID) -> None:
    if not isinstance(value, UUID):
        raise ModelValidationError(ModelCode.INVALID)


def _version(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ModelValidationError(ModelCode.INVALID)
    try:
        return value.astimezone(UTC)
    except OverflowError:
        raise ModelValidationError(ModelCode.INVALID) from None


def _next_update(previous: datetime) -> datetime:
    now = datetime.now(UTC)
    if now > previous:
        return now
    try:
        return previous + timedelta(microseconds=1)
    except OverflowError:
        raise ModelValidationError(ModelCode.INVALID) from None


class ModelService:
    """通过短事务管理本地模型配置，写入时由数据库裁决关联和唯一性。"""

    def __init__(self, database: Database, credentials: CredentialService) -> None:
        self._database = database
        self._credentials = credentials

    async def create(self, config: ModelInput) -> ModelInfo:
        """创建模型，供应商停用时也允许维护模型配置。"""
        async with self._repository(writing_config=True) as repo:
            return await repo.add(uuid7(), config, datetime.now(UTC))

    async def get(self, model_id: UUID) -> ModelInfo:
        """读取模型配置，不受启用状态限制。"""
        _check_id(model_id)

        async with self._repository() as repo:
            info = await repo.get(model_id)

        if info is None:
            raise ModelError(ModelCode.NOT_FOUND)

        return info

    async def list_models(
        self,
        *,
        provider_id: UUID | None = None,
        selectable_only: bool = False,
        after_id: UUID | None = None,
        limit: int = 100,
    ) -> ModelPage:
        """按 ID 升序分页。可选仅表示双方已启用，不保证远端可用。"""
        if type(limit) is not int or not 1 <= limit <= 200 or not isinstance(selectable_only, bool):
            raise ModelValidationError(ModelCode.INVALID)

        if provider_id is not None:
            _check_id(provider_id)

        if after_id is not None:
            _check_id(after_id)

        async with self._repository() as repo:
            return await repo.list_after(
                provider_id=provider_id,
                selectable_only=selectable_only,
                after_id=after_id,
                limit=limit,
            )

    async def update(
        self,
        model_id: UUID,
        *,
        expected_updated_at: datetime,
        config: ModelInput,
    ) -> ModelInfo:
        """按版本替换完整配置，允许更换供应商。"""
        _check_id(model_id)
        expected = _version(expected_updated_at)

        async with self._repository(writing_config=True) as repo:
            info = await repo.update(model_id, config, expected, _next_update(expected))

            if info is None:
                raise ModelError(ModelCode.CONFLICT)

            return info

    async def set_enabled(
        self,
        model_id: UUID,
        *,
        expected_updated_at: datetime,
        enabled: bool,
    ) -> ModelInfo:
        """按版本修改当前模型的启用状态，供应商状态保持不变。"""
        _check_id(model_id)

        if not isinstance(enabled, bool):
            raise ModelValidationError(ModelCode.INVALID)

        expected = _version(expected_updated_at)

        async with self._repository() as repo:
            info = await repo.set_enabled(model_id, enabled, expected, _next_update(expected))

            if info is None:
                raise ModelError(ModelCode.CONFLICT)

            return info

    async def delete(self, model_id: UUID, *, expected_updated_at: datetime) -> None:
        """删除模型，已修改或已删除的记录返回冲突。"""
        _check_id(model_id)
        expected = _version(expected_updated_at)

        async with self._repository() as repo:
            if not await repo.delete(model_id, expected):
                raise ModelError(ModelCode.CONFLICT)

    async def resolve(
        self,
        model_id: UUID,
        *,
        overrides: ModelParameters | None = None,
    ) -> ModelRuntimeConfig:
        """取得单次调用快照。等待凭据期间配置发生变化时，拒绝返回旧配置。"""
        _check_id(model_id)

        async with self._repository() as repo:
            snapshot = await repo.load_runtime(model_id)

        if snapshot is None:
            raise ModelError(ModelCode.NOT_FOUND)

        model, provider = snapshot

        if provider is None:
            raise ModelError(ModelCode.PROVIDER_NOT_FOUND)

        if not model.config.enabled:
            raise ModelError(ModelCode.DISABLED)

        if not provider.config.enabled:
            raise ModelError(ModelCode.PROVIDER_DISABLED)

        parameters, issues = model.config.resolve_parameters(overrides)

        api_key = None

        # 已启用的连接只有匿名访问允许没有凭据，ProviderInput 已校验该约束。
        credential_id = provider.config.credential_id

        if credential_id is not None:
            api_key = await self._credentials.resolve(
                credential_id,
                expected_kind="api_key",
            )

            # 凭据服务自行复查凭据版本，这里只复查模型和供应商。
            async with self._repository() as repo:
                if not await repo.runtime_is_current(model, provider):
                    raise ModelError(ModelCode.CONFLICT)

        return ModelRuntimeConfig(
            model=model,
            provider=provider,
            parameters=parameters,
            issues=issues,
            api_key=api_key,
        )

    @asynccontextmanager
    async def _repository(self, *, writing_config: bool = False) -> AsyncGenerator[ModelRepository]:
        try:
            async with self._database.transaction() as session:
                yield ModelRepository(session)
        except JSONDecodeError as exc:
            # SQLite 可能保存非 JSON 文本，ORM 在构造行对象前就会解析失败。
            raise DatabaseOperationError(DatabaseCode.OPERATION_FAILED, detail="模型存储配置无效") from exc
        except DatabaseConstraintError as exc:
            # 仅创建和完整更新会改变供应商引用或远端模型标识。
            code = model_constraint(exc) if writing_config else None

            if code is None:
                raise

            raise ModelError(code) from exc
