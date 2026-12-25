"""管理供应商连接、认证引用和启用状态，不解析密钥或访问远端。"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid7

from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialError
from app.credentials.service import CredentialService
from app.model_provider.codes import ProviderCode
from app.model_provider.errors import ProviderError, ProviderValidationError
from app.model_provider.persistence.constraints import provider_constraint
from app.model_provider.persistence.provider_repository import ProviderRepository
from app.model_provider.provider_types import ProviderInfo, ProviderInput, ProviderPage, check_id, check_revision
from app.pagination import DEFAULT_PAGE_SIZE, is_valid_page_size
from app.storage.database import Database
from app.storage.errors import DatabaseConstraintError
from app.storage.versioning import MAX_REVISION


def _check_config(config: ProviderInput) -> None:
    if not isinstance(config, ProviderInput):
        raise ProviderValidationError(ProviderCode.INVALID)


class ProviderService:
    """使用同一数据库上的凭据服务，每次写操作独立提交。"""

    def __init__(self, database: Database, credentials: CredentialService) -> None:
        self._database = database
        self._credentials = credentials

    async def create(self, config: ProviderInput) -> ProviderInfo:
        """创建供应商连接，未启用时允许暂不配置 API 密钥。"""
        _check_config(config)
        await self._check_credential(config)

        async with self._repository(operation="write_config") as repo:
            return await repo.add(
                uuid7(),
                config=config,
                now=datetime.now(UTC),
            )

    async def get(self, provider_id: UUID) -> ProviderInfo:
        """查询可用于编辑的完整配置快照。"""
        check_id(provider_id)

        async with self._repository() as repo:
            info = await repo.get(provider_id)

        if info is None:
            raise ProviderError(ProviderCode.NOT_FOUND)

        return info

    async def list_providers(
        self,
        *,
        after_id: UUID | None = None,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> ProviderPage:
        """按供应商 ID 升序分页，包含停用的供应商。"""
        if not is_valid_page_size(limit):
            raise ProviderValidationError(ProviderCode.INVALID)

        if after_id is not None:
            check_id(after_id)

        async with self._repository() as repo:
            return await repo.list_after(
                after_id=after_id,
                limit=limit,
            )

    async def update(
        self,
        provider_id: UUID,
        *,
        config: ProviderInput,
        expected_revision: int,
    ) -> ProviderInfo:
        """按版本替换完整配置。"""
        check_id(provider_id)
        check_revision(expected_revision)
        _check_config(config)

        if expected_revision == MAX_REVISION:
            raise ProviderError(ProviderCode.CONFLICT)

        await self._check_credential(config)

        async with self._repository(operation="write_config") as repo:
            saved = await repo.update(
                provider_id,
                config=config,
                expected_revision=expected_revision,
                now=datetime.now(UTC),
            )

            if saved is None:
                raise ProviderError(ProviderCode.CONFLICT)

            return saved

    async def delete(self, provider_id: UUID, *, expected_revision: int) -> None:
        """按版本删除无模型引用的供应商，保留关联凭据。"""
        check_id(provider_id)
        check_revision(expected_revision)

        async with self._repository(operation="delete") as repo:
            deleted = await repo.delete(provider_id, expected_revision=expected_revision)

            if not deleted:
                raise ProviderError(ProviderCode.CONFLICT)

    async def _check_credential(self, config: ProviderInput) -> None:
        if config.credential_id is None:
            return

        # 只查不可变的凭据类型，结束读事务后再写供应商。期间发生的删除由外键裁决。
        try:
            info = await self._credentials.get_info(config.credential_id)
        except CredentialError as exc:
            if exc.error is CredentialCode.NOT_FOUND:
                raise ProviderError(ProviderCode.CREDENTIAL_NOT_FOUND) from exc

            raise

        if info.kind != "api_key":
            raise ProviderError(ProviderCode.CREDENTIAL_KIND_MISMATCH)

    @asynccontextmanager
    async def _repository(
        self,
        *,
        operation: Literal[
            "other",
            "write_config",
            "delete",
        ] = "other",
    ) -> AsyncGenerator[ProviderRepository]:
        """根据供应商配置写入或删除操作翻译数据库约束。"""
        try:
            async with self._database.transaction() as session:
                yield ProviderRepository(session)

        except DatabaseConstraintError as exc:
            if operation == "other":
                raise

            code = provider_constraint(
                exc,
                deleting=operation == "delete",
            )

            if code is None:
                raise

            raise ProviderError(code) from exc
