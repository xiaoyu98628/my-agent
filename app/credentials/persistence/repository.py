"""在调用方的事务中读写凭据，密文仅通过专用查询读取。"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.credentials.errors import CredentialValidationError
from app.credentials.persistence.models import Credential
from app.credentials.types import (
    CredentialInfo,
    CredentialValue,
    EncryptedSecret,
    EnvReference,
    StoredCredential,
    check_encrypted_metadata,
    encode_credential_kind,
)
from app.storage.codes import DatabaseCode
from app.storage.errors import DatabaseOperationError
from app.storage.orm.reading import reading_rows
from app.storage.versioning import MAX_REVISION

# 创建、查询和替换共用同一份元信息列清单，避免 RETURNING 带回密文。
_INFO_COLUMNS = (
    Credential.id,
    Credential.kind,
    Credential.source,
    Credential.env_name,
    Credential.key_id,
    Credential.format_version,
    Credential.created_at,
    Credential.updated_at,
    Credential.revision,
)


def _source_fields(value: CredentialValue) -> dict[str, object]:
    # 切换凭据来源时，必须在同一条 SQL 中清空旧来源的字段。
    if isinstance(value, EnvReference):
        return {
            "source": "env",
            "env_name": value.env_name,
            "key_id": None,
            "format_version": None,
            "sealed_secret": None,
        }

    if isinstance(value, EncryptedSecret):
        return {
            "source": "encrypted",
            "env_name": None,
            "key_id": value.key_id,
            "format_version": value.format_version,
            "sealed_secret": value.sealed_secret,
        }

    raise TypeError("不支持的凭据来源")


def _check_stored_kind(kind: str) -> None:
    try:
        encode_credential_kind(kind)

    except CredentialValidationError as exc:
        raise DatabaseOperationError(
            DatabaseCode.OPERATION_FAILED,
            detail="凭据存储数据无效",
        ) from exc


@dataclass(frozen=True, slots=True)
class _EncryptedMetadata:
    """只包含密钥标识和格式版本，不持有凭据密文。"""

    key_id: str
    format_version: int


def _invalid_source() -> DatabaseOperationError:
    return DatabaseOperationError(
        DatabaseCode.OPERATION_FAILED,
        detail="凭据来源与存储字段不一致",
    )


def _decode_source_metadata(
    *,
    source: str,
    env_name: str | None,
    key_id: str | None,
    format_version: int | None,
) -> EnvReference | _EncryptedMetadata:
    """统一检查凭据来源对应的元信息，不读取密文。"""
    try:
        match source, env_name, key_id, format_version:
            case "env", str(name), None, None:
                return EnvReference(name)

            case "encrypted", None, str(key), int(version):
                check_encrypted_metadata(key, version)

                return _EncryptedMetadata(
                    key_id=key,
                    format_version=version,
                )

            case _:
                raise _invalid_source()

    except CredentialValidationError as exc:
        raise DatabaseOperationError(
            DatabaseCode.OPERATION_FAILED,
            detail="凭据存储数据无效",
        ) from exc


def _decode_value(
    metadata: EnvReference | _EncryptedMetadata,
    sealed_secret: bytes | None,
) -> CredentialValue:
    """对完整凭据查询进行额外检查，拒绝来源和密文不一致的记录。"""
    if isinstance(metadata, EnvReference):
        if sealed_secret is not None:
            raise _invalid_source()

        return metadata

    if not isinstance(sealed_secret, bytes):
        raise _invalid_source()

    try:
        return EncryptedSecret(
            key_id=metadata.key_id,
            format_version=metadata.format_version,
            sealed_secret=sealed_secret,
        )

    except CredentialValidationError as exc:
        raise DatabaseOperationError(
            DatabaseCode.OPERATION_FAILED,
            detail="凭据存储数据无效",
        ) from exc


class CredentialRepository:
    """绑定当前业务操作的 Session，提交和回滚由调用方负责。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(
        self,
        credential_id: UUID,
        *,
        kind: str,
        value: CredentialValue,
        now: datetime,
    ) -> CredentialInfo:
        """创建凭据并返回数据库分配初始版本后的元信息。"""
        encode_credential_kind(kind)

        stmt = (
            insert(Credential)
            .values(
                id=credential_id,
                kind=kind,
                created_at=now,
                updated_at=now,
                **_source_fields(value),
            )
            .returning(*_INFO_COLUMNS)
        )

        with reading_rows("凭据"):
            row = (await self._session.execute(stmt)).mappings().one()

        return CredentialInfo(**row)

    async def get_info(
        self,
        credential_id: UUID,
    ) -> CredentialInfo | None:
        """按标识读取凭据元信息，不加载密文。"""
        stmt = select(*_INFO_COLUMNS).where(
            Credential.id == credential_id,
        )

        with reading_rows("凭据"):
            row = (await self._session.execute(stmt)).mappings().one_or_none()

        if row is None:
            return None

        info = CredentialInfo(**row)

        _check_stored_kind(info.kind)

        _decode_source_metadata(
            source=info.source,
            env_name=info.env_name,
            key_id=info.key_id,
            format_version=info.format_version,
        )

        return info

    async def get_for_use(
        self,
        credential_id: UUID,
    ) -> tuple[StoredCredential, int] | None:
        """在同一条查询中读取凭据来源、密文和记录版本。"""
        stmt = select(
            Credential.kind,
            Credential.source,
            Credential.env_name,
            Credential.key_id,
            Credential.format_version,
            Credential.sealed_secret,
            Credential.revision,
        ).where(
            Credential.id == credential_id,
        )

        with reading_rows("凭据"):
            row = (await self._session.execute(stmt)).one_or_none()

        if row is None:
            return None

        (
            kind,
            source,
            env_name,
            key_id,
            format_version,
            sealed_secret,
            revision,
        ) = row

        _check_stored_kind(kind)

        metadata = _decode_source_metadata(
            source=source,
            env_name=env_name,
            key_id=key_id,
            format_version=format_version,
        )

        value = _decode_value(
            metadata,
            sealed_secret,
        )

        record = StoredCredential(
            id=credential_id,
            kind=kind,
            value=value,
        )

        return record, revision

    async def replace_source(
        self,
        current: CredentialInfo,
        *,
        value: CredentialValue,
        now: datetime,
    ) -> CredentialInfo | None:
        """仅在原版本仍有效且可递增时替换来源，返回新的元信息。"""
        stmt = (
            update(Credential)
            .where(
                Credential.id == current.id,
                Credential.revision == current.revision,
                Credential.revision < MAX_REVISION,
            )
            .values(
                **_source_fields(value),
                updated_at=now,
                revision=Credential.revision + 1,
            )
            .returning(*_INFO_COLUMNS)
        )

        with reading_rows("凭据"):
            row = (await self._session.execute(stmt)).mappings().one_or_none()

        return CredentialInfo(**row) if row is not None else None

    async def delete(self, credential_id: UUID, *, expected_revision: int) -> bool:
        """按版本删除凭据，引用保护交给数据库外键。"""
        stmt = (
            delete(Credential)
            .where(
                Credential.id == credential_id,
                Credential.revision == expected_revision,
            )
            .returning(Credential.id)
        )

        return await self._session.scalar(stmt) is not None
