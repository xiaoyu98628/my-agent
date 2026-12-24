"""在调用方的事务中读写凭据，密文仅通过专用查询读取。"""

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


def _check_source_metadata(info: CredentialInfo) -> None:
    """校验凭据来源与存储字段是否一致，不额外读取密文。"""
    try:
        match info.source, info.env_name, info.key_id, info.format_version:
            case "env", str(name), None, None:
                EnvReference(name)

            case "encrypted", None, str(key), int(version):
                check_encrypted_metadata(key, version)

            case _:
                raise DatabaseOperationError(
                    DatabaseCode.OPERATION_FAILED,
                    detail="凭据来源与存储字段不一致",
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

    async def get_info(self, credential_id: UUID) -> CredentialInfo | None:
        """按标识读取元信息，不加载密文。"""
        stmt = select(*_INFO_COLUMNS).where(
            Credential.id == credential_id,
        )

        with reading_rows("凭据"):
            row = (await self._session.execute(stmt)).mappings().one_or_none()

        if row is None:
            return None

        info = CredentialInfo(**row)

        _check_stored_kind(info.kind)
        _check_source_metadata(info)

        return info

    async def get_for_use(self, credential_id: UUID) -> tuple[StoredCredential, int] | None:
        """在同一条 SQL 中读取凭据内容和对应的记录版本。"""
        stmt = select(
            Credential.kind,
            Credential.source,
            Credential.env_name,
            Credential.key_id,
            Credential.format_version,
            Credential.sealed_secret,
            Credential.revision,
        ).where(Credential.id == credential_id)

        with reading_rows("凭据"):
            row = (await self._session.execute(stmt)).one_or_none()

        if row is None:
            return None

        kind, source, env_name, key_id, format_version, sealed_secret, revision = row

        _check_stored_kind(kind)

        try:
            match source, env_name, key_id, format_version, sealed_secret:
                case "env", str(name), None, None, None:
                    value = EnvReference(name)

                case "encrypted", None, str(key), int(version), bytes(data):
                    value = EncryptedSecret(
                        key_id=key,
                        format_version=version,
                        sealed_secret=data,
                    )

                case _:
                    raise DatabaseOperationError(
                        DatabaseCode.OPERATION_FAILED,
                        detail="凭据来源与存储字段不一致",
                    )

        except CredentialValidationError as exc:
            raise DatabaseOperationError(
                DatabaseCode.OPERATION_FAILED,
                detail="凭据存储数据无效",
            ) from exc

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
