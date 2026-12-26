"""管理模型配置，分步准备调用快照并按需授权。"""

from datetime import UTC, datetime
from uuid import UUID, uuid7

from app.credentials.service import CredentialService
from app.model_provider.codes import ModelCode
from app.model_provider.errors import ModelError, ModelValidationError
from app.model_provider.model_types import (
    AuthorizedRuntime,
    ModelInfo,
    ModelInput,
    ModelPage,
    PreparedRuntime,
    check_id,
    check_revision,
)
from app.model_provider.parameters import ModelParameters
from app.model_provider.persistence.constraints import model_constraint
from app.model_provider.persistence.model_repository import ModelRepository
from app.pagination import DEFAULT_PAGE_SIZE, is_valid_page_size
from app.storage.database import Database, repository_transaction
from app.storage.errors import DatabaseConstraintError
from app.validation import MAX_DISPLAY_NAME_CHARS


def _check_config(config: ModelInput) -> None:
    if not isinstance(config, ModelInput) or len(config.display_name) > MAX_DISPLAY_NAME_CHARS:
        raise ModelValidationError(ModelCode.INVALID)


def _translate_write_config(
    exc: DatabaseConstraintError,
) -> ModelError | None:
    """翻译模型配置写入时的供应商引用和唯一性约束。"""
    code = model_constraint(exc)

    if code is None:
        return None

    return ModelError(code)


class ModelService:
    """通过短事务管理本地模型配置，写入时由数据库裁决关联和唯一性。"""

    def __init__(self, database: Database, credentials: CredentialService) -> None:
        self._database = database
        self._credentials = credentials

    async def create(self, config: ModelInput) -> ModelInfo:
        """创建模型，供应商停用时也允许维护模型配置。"""
        _check_config(config)

        async with repository_transaction(
            self._database,
            ModelRepository,
            final_write=True,
            translate=_translate_write_config,
        ) as repo:
            return await repo.add(
                uuid7(),
                config=config,
                now=datetime.now(UTC),
            )

    async def get(self, model_id: UUID) -> ModelInfo:
        """读取模型配置，不受启用状态限制。"""
        check_id(model_id)

        async with repository_transaction(
            self._database,
            ModelRepository,
        ) as repo:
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
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> ModelPage:
        """按模型 ID 升序分页，可选择只返回已启用的模型和供应商。"""
        if not is_valid_page_size(limit):
            raise ModelValidationError(ModelCode.INVALID)

        if not isinstance(selectable_only, bool):
            raise ModelValidationError(ModelCode.INVALID)

        if provider_id is not None:
            check_id(provider_id)

        if after_id is not None:
            check_id(after_id)

        async with repository_transaction(
            self._database,
            ModelRepository,
        ) as repo:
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
        config: ModelInput,
        expected_revision: int,
    ) -> ModelInfo:
        """按版本替换完整配置。"""
        check_id(model_id)
        check_revision(expected_revision)
        _check_config(config)

        async with repository_transaction(
            self._database,
            ModelRepository,
            final_write=True,
            translate=_translate_write_config,
        ) as repo:
            saved = await repo.update(
                model_id,
                config=config,
                expected_revision=expected_revision,
                now=datetime.now(UTC),
            )

            if saved is None:
                raise ModelError(ModelCode.CONFLICT)

            return saved

    async def set_enabled(
        self,
        model_id: UUID,
        *,
        enabled: bool,
        expected_revision: int,
    ) -> ModelInfo:
        """只改变模型启用状态，保留其他配置和供应商状态。"""
        check_id(model_id)
        check_revision(expected_revision)

        if not isinstance(enabled, bool):
            raise ModelValidationError(ModelCode.INVALID)

        async with repository_transaction(
            self._database,
            ModelRepository,
            final_write=True,
        ) as repo:
            saved = await repo.set_enabled(
                model_id,
                enabled=enabled,
                expected_revision=expected_revision,
                now=datetime.now(UTC),
            )

            if saved is None:
                raise ModelError(ModelCode.CONFLICT)

            return saved

    async def delete(self, model_id: UUID, *, expected_revision: int) -> None:
        """按版本删除模型，保留供应商和凭据。"""
        check_id(model_id)
        check_revision(expected_revision)

        async with repository_transaction(
            self._database,
            ModelRepository,
            final_write=True,
        ) as repo:
            deleted = await repo.delete(model_id, expected_revision=expected_revision)

            if not deleted:
                raise ModelError(ModelCode.CONFLICT)

    async def prepare(
        self,
        model_id: UUID,
        *,
        overrides: ModelParameters | None = None,
    ) -> PreparedRuntime:
        """加载模型与供应商并合并参数，不访问环境变量或系统密钥库。"""
        check_id(model_id)

        if overrides is not None and not isinstance(overrides, ModelParameters):
            raise ModelValidationError(ModelCode.INVALID)

        async with repository_transaction(
            self._database,
            ModelRepository,
        ) as repo:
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

        return PreparedRuntime(
            model=model,
            provider=provider,
            parameters=parameters,
            issues=issues,
        )

    async def authorize(self, prepared: PreparedRuntime) -> AuthorizedRuntime:
        """供已完成本地校验的调用使用，快照失效时拒绝发送。"""
        if not isinstance(prepared, PreparedRuntime):
            raise ModelValidationError(ModelCode.INVALID)

        # 流可能在进入上下文之后才开始消费，旧快照应在请求密钥前失效。
        await self._check_current(prepared)

        config = prepared.provider.config

        if config.auth_type == "none":
            return AuthorizedRuntime(prepared=prepared, auth="anonymous")

        if config.credential_id is None:
            raise ModelError(ModelCode.CONFLICT)

        secret = await self._credentials.resolve(
            config.credential_id,
            expected_kind="api_key",
        )

        # 凭据服务自行复查凭据版本。授权等待期间，模型和供应商也可能发生变化。
        await self._check_current(prepared)

        return AuthorizedRuntime(prepared=prepared, auth=secret)

    async def _check_current(self, prepared: PreparedRuntime) -> None:
        async with repository_transaction(
            self._database,
            ModelRepository,
        ) as repo:
            current = await repo.runtime_is_current(prepared.model, prepared.provider)

        if not current:
            raise ModelError(ModelCode.CONFLICT)
