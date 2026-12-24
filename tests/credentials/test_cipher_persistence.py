"""在隔离的 SQLite 和 PostgreSQL 中验证凭据加密持久化、重新加载、更新及篡改检测。"""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid7

import pytest
from pydantic import SecretStr
from sqlalchemy import select, update

from app.bootstrap.build import open_application_database
from app.config.database import DatabaseSettings
from app.credentials.cipher import CredentialCipher
from app.credentials.codes import CredentialCode
from app.credentials.errors import (
    CredentialDecryptionError,
    CredentialError,
    CredentialKeyNotFoundError,
)
from app.credentials.key_store import SystemKeyStore
from app.credentials.persistence.models import Credential
from app.credentials.persistence.repository import CredentialRepository
from app.credentials.types import StoredCredential
from app.storage.database import Database, open_database
from tests.credentials.memory_keyring import MemoryKeyring

pytestmark = pytest.mark.asyncio

_CREATED = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
_KIND = "api_key"
_SECRET = SecretStr("  private-marker-测试\n")


async def test_encrypted_credential_survives_restart_and_update(
    startup_settings: DatabaseSettings, tmp_path: Path, backend: MemoryKeyring
) -> None:
    # 使用真实迁移和独立连接池，保证跨事务读取的是数据库中已提交的字节。
    def client() -> CredentialCipher:
        return CredentialCipher(SystemKeyStore(tmp_path / "profile", backend_factory=lambda: backend))

    uid = uuid7()
    original = await client().encrypt(credential_id=uid, kind=_KIND, secret=_SECRET)
    async with open_application_database(startup_settings) as db, db.transaction() as session:
        await CredentialRepository(session).add(credential_id=uid, kind=_KIND, value=original, now=_CREATED)

    async with open_database(startup_settings) as db, db.transaction() as session:
        row = (
            await session.execute(
                select(
                    Credential.source,
                    Credential.env_name,
                    Credential.key_id,
                    Credential.format_version,
                    Credential.sealed_secret,
                ).where(Credential.id == uid)
            )
        ).one()
        assert tuple(row) == ("encrypted", None, original.key_id, original.format_version, original.sealed_secret)
        assert b"private-marker" not in row.sealed_secret
        repo = CredentialRepository(session)
        snapshot = await repo.get_info(uid)
        saved = await repo.get_for_use(uid)

    assert snapshot is not None and saved is not None
    assert saved == (StoredCredential(uid, _KIND, original), 1)
    assert snapshot.revision == 1
    assert await client().decrypt(saved[0]) == _SECRET

    # 共用数据库的另一台客户端缺少主密钥时，不能隐式创建替代密钥。
    foreign = MemoryKeyring()
    other = CredentialCipher(SystemKeyStore(tmp_path / "other", backend_factory=lambda: foreign))
    with pytest.raises(CredentialKeyNotFoundError):
        await other.decrypt(saved[0])
    assert foreign.writes == 0

    changed = SecretStr("new-private-marker")
    replacement = await client().encrypt(credential_id=uid, kind=_KIND, secret=changed)
    async with open_database(startup_settings) as db, db.transaction() as session:
        assert await CredentialRepository(session).replace_source(
            snapshot, value=replacement, now=_CREATED + timedelta(microseconds=1)
        )

    async with open_application_database(startup_settings) as db, db.transaction() as session:
        updated = await CredentialRepository(session).get_for_use(uid)
    assert updated is not None
    assert updated == (StoredCredential(uid, _KIND, replacement), 2)
    assert await client().decrypt(updated[0]) == changed
    assert backend.writes == 1


@pytest.mark.parametrize("change", ["copy", "kind", "ciphertext", "version"])
async def test_reject_modified_database_record(database: Database, store: SystemKeyStore, change: str) -> None:
    cipher = CredentialCipher(store)
    uid = uuid7()
    value = await cipher.encrypt(credential_id=uid, kind=_KIND, secret=_SECRET)
    async with database.transaction() as session:
        await CredentialRepository(session).add(credential_id=uid, kind=_KIND, value=value, now=_CREATED)

    # 模拟存储层改动，保持表约束有效，验证读取后仍会执行认证和格式检查。
    target = uid
    async with database.transaction() as session:
        stmt = update(Credential).where(Credential.id == uid)
        if change == "copy":
            target = uuid7()
            await CredentialRepository(session).add(credential_id=target, kind=_KIND, value=value, now=_CREATED)
        elif change == "kind":
            await session.execute(stmt.values(kind="password"))
        elif change == "ciphertext":
            altered = bytearray(value.sealed_secret)
            altered[12] ^= 1
            await session.execute(stmt.values(sealed_secret=bytes(altered)))
        else:
            await session.execute(stmt.values(format_version=2))

    async with database.transaction() as session:
        record = await CredentialRepository(session).get_for_use(target)
    assert record is not None
    with pytest.raises(CredentialError) as caught:
        await cipher.decrypt(record[0])
    if change == "version":
        assert type(caught.value) is CredentialError
        assert caught.value.error is CredentialCode.UNSUPPORTED_FORMAT
    else:
        assert isinstance(caught.value, CredentialDecryptionError)
        assert caught.value.error is CredentialCode.DECRYPTION_FAILED
