"""管理供应商连接、认证引用和启用状态，不解析密钥或访问远端。"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid7

from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialError
from app.credentials.service import CredentialService
from app.model_provider.codes import ProviderCode
from app.model_provider.errors import ProviderError, ProviderValidationError
from app.model_provider.persistence.constraints import provider_constraint
from app.model_provider.persistence.repository import ProviderRepository
from app.model_provider.types import ProviderInfo, ProviderInput, ProviderPage
from app.storage.database import Database
from app.storage.errors import DatabaseConstraintError


def _check_id(value: UUID) -> None:
    if not isinstance(value, UUID):
        raise ProviderValidationError(ProviderCode.INVALID)


def _version(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ProviderValidationError(ProviderCode.INVALID)

    try:
        return value.astimezone(UTC)
    except OverflowError:
        raise ProviderValidationError(ProviderCode.INVALID) from None


class ProviderService:
    """使用同一数据库上的凭据服务，每次写操作独立提交。"""

    def __init__(self, database: Database, credentials: CredentialService) -> None:
        self._database = database
        self._credentials = credentials

    async def create(self, config: ProviderInput) -> ProviderInfo:
        """创建供应商连接，未启用时允许暂不配置 API 密钥。"""
        await self._check_credential(config)

        async with self._writer() as repo:
            return await repo.add(uuid7(), config, datetime.now(UTC))

    async def get(self, provider_id: UUID) -> ProviderInfo:
        """查询可用于编辑的完整配置快照。"""
        _check_id(provider_id)

        async with self._database.transaction() as session:
            info = await ProviderRepository(session).get(provider_id)

        if info is None:
            raise ProviderError(ProviderCode.NOT_FOUND)

        return info

    async def list_providers(self, *, after_id: UUID | None = None, limit: int = 100) -> ProviderPage:
        """按 ID 升序分页，包含已停用的供应商。"""
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ProviderValidationError(ProviderCode.INVALID)

        if after_id is not None:
            _check_id(after_id)

        async with self._database.transaction() as session:
            return await ProviderRepository(session).list_after(after_id, limit)

    async def update(
        self,
        provider_id: UUID,
        *,
        expected_updated_at: datetime,
        config: ProviderInput,
    ) -> ProviderInfo:
        """按版本替换完整配置，启停和凭据变更可一次提交。"""
        _check_id(provider_id)
        expected = _version(expected_updated_at)

        # 即使系统时间回拨，同一条记录的版本也必须递增。
        now = datetime.now(UTC)

        if now <= expected:
            try:
                now = expected + timedelta(microseconds=1)
            except OverflowError:
                raise ProviderValidationError(ProviderCode.INVALID) from None

        await self._check_credential(config)

        async with self._writer() as repo:
            info = await repo.update(provider_id, config, expected, now)

            if info is None:
                raise ProviderError(ProviderCode.CONFLICT)

            return info

    async def delete(self, provider_id: UUID, *, expected_updated_at: datetime) -> None:
        """按版本删除无模型引用的连接，保留关联凭据。"""
        _check_id(provider_id)
        expected = _version(expected_updated_at)

        async with self._writer(deleting=True) as repo:
            if not await repo.delete(provider_id, expected):
                raise ProviderError(ProviderCode.CONFLICT)

    async def _check_credential(self, config: ProviderInput) -> None:
        if config.credential_id is None:
            return

        # 凭据类型创建后不可变。先结束元信息查询，避免在写事务中嵌套取连接。
        info = await self._credentials.get_info(config.credential_id)

        if info.kind != "api_key":
            raise CredentialError(CredentialCode.KIND_MISMATCH)

    @asynccontextmanager
    async def _writer(self, *, deleting: bool = False) -> AsyncGenerator[ProviderRepository]:
        try:
            async with self._database.transaction() as session:
                yield ProviderRepository(session)

        except DatabaseConstraintError as exc:
            code = provider_constraint(exc, deleting=deleting)

            if code is None:
                raise

            raise ProviderError(code) from exc
