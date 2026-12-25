"""管理凭据元信息、来源变更和运行时解析。"""

from collections.abc import Mapping
from datetime import UTC, datetime
from uuid import UUID, uuid7

from pydantic import SecretStr

from app.credentials.cipher import CredentialCipher
from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialEnvUnavailableError, CredentialError
from app.credentials.persistence.constraints import is_credential_reference_error
from app.credentials.persistence.repository import CredentialRepository
from app.credentials.types import (
    CredentialInfo,
    CredentialInput,
    CredentialValue,
    EnvReference,
    check_id,
    check_revision,
    encode_credential_kind,
)
from app.storage.database import Database, repository_transaction
from app.storage.errors import DatabaseConstraintError
from app.storage.versioning import MAX_REVISION


def _check_source(source: CredentialInput) -> None:
    if not isinstance(source, EnvReference | SecretStr):
        raise TypeError("凭据来源必须是 EnvReference 或 SecretStr")


def _translate_delete(
    exc: DatabaseConstraintError,
) -> CredentialError | None:
    """只将明确的凭据引用冲突转换为正在使用。"""
    if is_credential_reference_error(exc):
        return CredentialError(
            CredentialCode.IN_USE,
        )

    return None


class CredentialService:
    """使用独立的短事务管理凭据，不缓存明文或持有 Session。"""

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

    async def create(self, *, kind: str, source: CredentialInput) -> CredentialInfo:
        """创建凭据并返回元信息，环境变量允许在使用前配置。"""
        _check_source(source)
        encode_credential_kind(kind)

        credential_id = uuid7()
        value = await self._prepare(credential_id, kind=kind, source=source)

        async with repository_transaction(
            self._database,
            CredentialRepository,
            final_write=True,
        ) as repo:
            return await repo.add(
                credential_id,
                kind=kind,
                value=value,
                now=datetime.now(UTC),
            )

    async def get_info(self, credential_id: UUID) -> CredentialInfo:
        """查询不含密文的凭据快照。"""
        check_id(credential_id)

        async with repository_transaction(
            self._database,
            CredentialRepository,
        ) as repo:
            info = await repo.get_info(credential_id)

        if info is None:
            raise CredentialError(CredentialCode.NOT_FOUND)

        return info

    async def replace_source(
        self,
        credential_id: UUID,
        *,
        expected_revision: int,
        source: CredentialInput,
    ) -> CredentialInfo:
        """仅替换来源，保留凭据标识和类型。记录不存在或版本失效时返回冲突。"""
        check_id(credential_id)
        check_revision(expected_revision)
        _check_source(source)

        # 版本已达上限时无需请求系统密钥库授权，删除和解析仍然允许。
        if expected_revision == MAX_REVISION:
            raise CredentialError(CredentialCode.CONFLICT)

        current = await self._snapshot(credential_id, expected_revision)
        value = await self._prepare(current.id, kind=current.kind, source=source)

        # 等待密钥期间记录仍可能被修改，最终以数据库的条件更新为准。
        async with repository_transaction(
            self._database,
            CredentialRepository,
            final_write=True,
        ) as repo:
            saved = await repo.replace_source(
                current,
                value=value,
                now=datetime.now(UTC),
            )

            if saved is None:
                raise CredentialError(CredentialCode.CONFLICT)

            return saved

    async def delete(
        self,
        credential_id: UUID,
        *,
        expected_revision: int,
    ) -> None:
        """按版本删除凭据，保留已有密文可能依赖的主密钥。"""
        check_id(credential_id)
        check_revision(expected_revision)

        async with repository_transaction(
            self._database,
            CredentialRepository,
            final_write=True,
            translate=_translate_delete,
        ) as repo:
            deleted = await repo.delete(
                credential_id,
                expected_revision=expected_revision,
            )

            if not deleted:
                raise CredentialError(CredentialCode.CONFLICT)

    async def resolve(self, credential_id: UUID, *, expected_kind: str) -> SecretStr:
        """按需解析凭据，复查时记录已修改或删除则拒绝返回。"""
        check_id(credential_id)
        encode_credential_kind(expected_kind)

        async with repository_transaction(
            self._database,
            CredentialRepository,
        ) as repo:
            snapshot = await repo.get_for_use(credential_id)

        if snapshot is None:
            raise CredentialError(CredentialCode.NOT_FOUND)

        record, revision = snapshot

        if record.kind != expected_kind:
            raise CredentialError(CredentialCode.KIND_MISMATCH)

        # 密钥库可能等待用户授权，在事务外完成解析。
        if isinstance(record.value, EnvReference):
            secret = self._resolve_environment(record.value)
        else:
            secret = await self._cipher.decrypt(record)

        # 只复查元信息，不自动改用新的凭据。
        await self._snapshot(record.id, revision)

        return secret

    async def _snapshot(self, credential_id: UUID, expected_revision: int) -> CredentialInfo:
        async with repository_transaction(
            self._database,
            CredentialRepository,
        ) as repo:
            current = await repo.get_info(credential_id)

        if current is None or current.revision != expected_revision:
            raise CredentialError(CredentialCode.CONFLICT)

        return current

    async def _prepare(
        self,
        credential_id: UUID,
        *,
        kind: str,
        source: CredentialInput,
    ) -> CredentialValue:
        if isinstance(source, EnvReference):
            return source

        return await self._cipher.encrypt(
            credential_id=credential_id,
            kind=kind,
            secret=source,
        )

    def _resolve_environment(self, reference: EnvReference) -> SecretStr:
        text = self._environment.get(reference.env_name)

        if text is None:
            raise CredentialEnvUnavailableError(CredentialCode.ENV_MISSING)

        if not text:
            raise CredentialEnvUnavailableError(CredentialCode.ENV_EMPTY)

        return SecretStr(text)
