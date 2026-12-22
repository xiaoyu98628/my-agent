"""管理凭据元信息、来源变更和运行时解析。"""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid7

from pydantic import SecretStr

from app.credentials.cipher import CredentialCipher
from app.credentials.codes import CredentialCode
from app.credentials.errors import (
    CredentialConflictError,
    CredentialEnvUnavailableError,
    CredentialInUseError,
    CredentialKindMismatchError,
    CredentialNotFoundError,
    CredentialValidationError,
)
from app.credentials.persistence.constraints import (
    is_credential_reference_error,
)
from app.credentials.persistence.repository import CredentialRepository
from app.credentials.types import (
    CredentialInfo,
    CredentialValue,
    EnvReference,
)
from app.storage.codes import DatabaseCode
from app.storage.database import Database
from app.storage.errors import (
    DatabaseConstraintError,
    DatabaseOperationError,
)

type CredentialInput = EnvReference | SecretStr


def _next_update(previous: datetime) -> datetime:
    # 即使系统时间回拨或连续写入落在同一微秒，
    # 快照版本也必须递增。
    now = datetime.now(UTC)

    if now > previous:
        return now

    try:
        return previous + timedelta(microseconds=1)
    except OverflowError as exc:
        raise DatabaseOperationError(
            DatabaseCode.OPERATION_FAILED,
            detail="凭据更新时间超出可表示范围",
        ) from exc


async def _read_after_write(
    repo: CredentialRepository,
    credential_id: UUID,
) -> CredentialInfo:
    info = await repo.get_info(credential_id)

    if info is None:
        raise DatabaseOperationError(
            DatabaseCode.OPERATION_FAILED,
            detail="写入后无法读取凭据元信息",
        )

    return info


class CredentialService:
    """协调独立的凭据操作。每次操作使用短事务，不缓存明文或持有 Session。"""

    def __init__(
        self,
        database: Database,
        cipher: CredentialCipher,
        *,
        environment: Mapping[str, str],
    ) -> None:
        self._database = database
        self._cipher = cipher
        self._environment = environment

    async def create(
        self,
        *,
        kind: str,
        source: CredentialInput,
    ) -> CredentialInfo:
        """创建凭据并返回元信息。环境变量允许在使用前配置。"""
        credential_id = uuid7()

        value = await self._prepare(
            credential_id,
            kind,
            source,
        )

        async with self._database.transaction() as session:
            repo = CredentialRepository(session)

            await repo.add(
                credential_id=credential_id,
                kind=kind,
                value=value,
                created_at=datetime.now(UTC),
            )

            return await _read_after_write(
                repo,
                credential_id,
            )

    async def get_info(
        self,
        credential_id: UUID,
    ) -> CredentialInfo:
        """查询不含密文的凭据快照。"""
        async with self._database.transaction() as session:
            info = await CredentialRepository(
                session
            ).get_info(credential_id)

        if info is None:
            raise CredentialNotFoundError(
                CredentialCode.NOT_FOUND
            )

        return info

    async def replace_source(
        self,
        credential_id: UUID,
        *,
        expected_updated_at: datetime,
        source: CredentialInput,
    ) -> CredentialInfo:
        """仅在调用方读取的版本仍有效时替换来源，保留凭据标识和类型。"""
        current = await self._snapshot(
            credential_id,
            expected_updated_at,
        )

        value = await self._prepare(
            current.id,
            current.kind,
            source,
        )

        # 获取密钥时记录仍可能变化，
        # 最终以数据库条件更新的结果为准。
        async with self._database.transaction() as session:
            repo = CredentialRepository(session)

            changed = await repo.replace_source(
                current,
                value=value,
                updated_at=_next_update(current.updated_at),
            )

            if not changed:
                raise CredentialConflictError(
                    CredentialCode.CONFLICT
                )

            return await _read_after_write(
                repo,
                current.id,
            )

    async def delete(
        self,
        credential_id: UUID,
        *,
        expected_updated_at: datetime,
    ) -> None:
        """按快照删除凭据，保留其他凭据和历史密文可能使用的主密钥。"""
        current = await self._snapshot(
            credential_id,
            expected_updated_at,
        )

        try:
            async with self._database.transaction() as session:
                if not await CredentialRepository(
                    session
                ).delete(current):
                    raise CredentialConflictError(
                        CredentialCode.CONFLICT
                    )

        except DatabaseConstraintError as exc:
            if is_credential_reference_error(exc):
                raise CredentialInUseError(
                    CredentialCode.IN_USE
                ) from exc

            raise

    async def resolve(
        self,
        credential_id: UUID,
        *,
        expected_kind: str,
    ) -> SecretStr:
        """供受信任的业务组件解析凭据，复查时版本已变化则拒绝返回。"""
        async with self._database.transaction() as session:
            snapshot = await CredentialRepository(
                session
            ).get_for_use_with_version(credential_id)

        if snapshot is None:
            raise CredentialNotFoundError(
                CredentialCode.NOT_FOUND
            )

        record, updated_at = snapshot

        if record.kind != expected_kind:
            raise CredentialKindMismatchError(
                CredentialCode.KIND_MISMATCH
            )

        # 读取环境变量或等待系统密钥库授权时，
        # 不占用数据库连接。
        if isinstance(record.value, EnvReference):
            secret = self._resolve_environment(record.value)
        else:
            secret = await self._cipher.decrypt(record)

        # 只复查元信息。发生冲突时不自动改用新的凭据。
        await self._snapshot(
            record.id,
            updated_at,
        )

        return secret

    def _resolve_environment(
        self,
        reference: EnvReference,
    ) -> SecretStr:
        text = self._environment.get(reference.env_name)

        if text is None:
            raise CredentialEnvUnavailableError(
                CredentialCode.ENV_MISSING
            )

        if not text:
            raise CredentialEnvUnavailableError(
                CredentialCode.ENV_EMPTY
            )

        return SecretStr(text)

    async def _prepare(
        self,
        credential_id: UUID,
        kind: str,
        source: CredentialInput,
    ) -> CredentialValue:
        if isinstance(source, EnvReference):
            return source

        if isinstance(source, SecretStr):
            return await self._cipher.encrypt(
                credential_id=credential_id,
                kind=kind,
                secret=source,
            )

        raise TypeError("凭据来源必须是 EnvReference 或 SecretStr")

    async def _snapshot(
        self,
        credential_id: UUID,
        expected: datetime,
    ) -> CredentialInfo:
        if expected.utcoffset() is None:
            raise CredentialValidationError(
                CredentialCode.SNAPSHOT_NAIVE
            )

        try:
            expected_utc = expected.astimezone(UTC)
        except OverflowError as exc:
            raise CredentialValidationError(
                CredentialCode.SNAPSHOT_RANGE
            ) from exc

        async with self._database.transaction() as session:
            current = await CredentialRepository(
                session
            ).get_info(credential_id)

        if current is None or current.updated_at != expected_utc:
            raise CredentialConflictError(
                CredentialCode.CONFLICT
            )

        return current
