"""在调用方的事务中读写凭据，密文仅通过专用查询读取。"""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    String,
    delete,
    insert,
    or_,
    select,
    type_coerce,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialValidationError
from app.credentials.persistence.models import Credential
from app.credentials.types import (
    CredentialInfo,
    CredentialValue,
    EncryptedSecret,
    EnvReference,
    StoredCredential,
    encode_credential_kind,
)
from app.storage.codes import DatabaseCode
from app.storage.errors import DatabaseOperationError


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


class CredentialRepository:
    """绑定当前业务操作的 Session，提交和回滚由调用方负责。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(
        self,
        *,
        credential_id: UUID,
        kind: str,
        value: CredentialValue,
        created_at: datetime,
    ) -> None:
        """新增凭据，主键和创建时间由调用方提供，重复主键由数据库拒绝。"""
        encode_credential_kind(kind)

        stmt = insert(Credential).values(
            id=credential_id,
            kind=kind,
            created_at=created_at,
            updated_at=created_at,
            **_source_fields(value),
        )

        await self._session.execute(stmt)

    async def get_info(
        self,
        credential_id: UUID,
    ) -> CredentialInfo | None:
        """按主键查询凭据元信息，明确排除密文列。"""
        stmt = select(
            Credential.id,
            Credential.kind,
            Credential.source,
            Credential.env_name,
            Credential.key_id,
            Credential.format_version,
            Credential.created_at,
            Credential.updated_at,
        ).where(Credential.id == credential_id)

        row = (
            await self._session.execute(stmt)
        ).one_or_none()

        return CredentialInfo(*row) if row is not None else None

    async def get_for_use(
        self,
        credential_id: UUID,
    ) -> StoredCredential | None:
        """仅获取凭据存储内容，解析服务应使用带版本的查询。"""
        snapshot = await self.get_for_use_with_version(credential_id)

        return snapshot[0] if snapshot is not None else None

    async def get_for_use_with_version(
        self,
        credential_id: UUID,
    ) -> tuple[StoredCredential, datetime] | None:
        """在同一条 SQL 中读取凭据内容和该版本的更新时间。"""
        stmt = select(
            Credential.kind,
            Credential.source,
            Credential.env_name,
            Credential.key_id,
            Credential.format_version,
            Credential.sealed_secret,
            Credential.updated_at,
        ).where(Credential.id == credential_id)

        row = (
            await self._session.execute(stmt)
        ).one_or_none()

        if row is None:
            return None

        (
            kind,
            source,
            env,
            key,
            version,
            sealed,
            updated_at,
        ) = row

        try:
            match source, env, key, version, sealed:
                case "env", str(name), None, None, None:
                    value = EnvReference(name)

                case "encrypted", None, str(key_id), int(number), bytes(data):
                    value = EncryptedSecret(
                        key_id,
                        number,
                        data,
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

        return StoredCredential(
            credential_id,
            kind,
            value,
        ), updated_at

    async def replace_source(
        self,
        current: CredentialInfo,
        *,
        value: CredentialValue,
        updated_at: datetime,
    ) -> bool:
        """仅当快照仍匹配时替换凭据来源，记录已删除或发生变化时返回 False。"""
        try:
            if (
                updated_at.utcoffset() is None
                or updated_at.astimezone(UTC) <= current.updated_at
            ):
                raise CredentialValidationError(
                    CredentialCode.UPDATE_TIME_INVALID
                )

        except OverflowError as exc:
            raise CredentialValidationError(
                CredentialCode.UPDATE_TIME_INVALID
            ) from exc

        # 使用读取时的更新时间作为并发更新条件，
        # 防止旧快照覆盖新凭据。
        stmt = (
            update(Credential)
            .where(
                Credential.id == current.id,
                self._matches_timestamp(current.updated_at),
            )
            .values(
                updated_at=updated_at,
                **_source_fields(value),
            )
            .returning(Credential.id)
        )

        return (await self._session.scalar(stmt)) is not None

    async def delete(self, current: CredentialInfo) -> bool:
        """仅删除快照仍匹配的记录，保留外键约束对引用中凭据的保护。"""
        stmt = (
            delete(Credential)
            .where(
                Credential.id == current.id,
                self._matches_timestamp(current.updated_at),
            )
            .returning(Credential.id)
        )

        return (await self._session.scalar(stmt)) is not None

    def _matches_timestamp(
        self,
        expected: datetime,
    ) -> ColumnElement[bool]:
        exact = Credential.updated_at == expected

        if (
            expected.microsecond != 0
            or self._session.get_bind(
                mapper=Credential
            ).dialect.name != "sqlite"
        ):
            return exact

        # SQLite 的 CURRENT_TIMESTAMP 只保存到秒，
        # ORM 对同一整秒会写入 .000000。
        # 仅兼容这两种等价表示，保留其他时间点的微秒级并发检查。
        seconds = (
            expected
            .astimezone(UTC)
            .replace(tzinfo=None)
            .isoformat(" ", timespec="seconds")
        )

        return or_(
            exact,
            type_coerce(
                Credential.updated_at,
                String(),
            ) == seconds,
        )
