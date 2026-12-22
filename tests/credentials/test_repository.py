"""验证凭据仓储的密文隔离、事务边界、来源切换和并发写入。"""

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid7

import pytest
from sqlalchemy import event, func, insert, select
from sqlalchemy.engine import Connection
from sqlalchemy.orm import undefer

from app.bootstrap.build import open_application_database
from app.config.database import DatabaseSettings
from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialValidationError
from app.credentials.persistence.models import Credential
from app.credentials.persistence.repository import CredentialRepository
from app.credentials.types import CredentialInfo, CredentialValue, EncryptedSecret, EnvReference, StoredCredential
from app.model_provider.persistence.models import Provider
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseConstraintError, DatabaseOperationError

pytestmark = pytest.mark.asyncio

_ENV = EnvReference("DEMO_PROVIDER_TOKEN")
_SECRET = EncryptedSecret("demo-key", 1, b"\x00\xffmock_payload\x00")
_NOW = datetime(2026, 1, 2, 12, 0, 0, 123456, tzinfo=timezone(timedelta(hours=8)))
_LATER = _NOW + timedelta(microseconds=1)


async def _create(database: Database, value: CredentialValue = _ENV, *, created_at: datetime = _NOW) -> CredentialInfo:
    key = uuid7()
    async with database.transaction() as session:
        repo = CredentialRepository(session)
        await repo.add(credential_id=key, kind="api_key", value=value, created_at=created_at)
        snapshot = await repo.get_info(key)
        assert snapshot is not None
        return snapshot


@pytest.mark.parametrize("value", [_ENV, _SECRET], ids=["env", "encrypted"])
async def test_read_contract(database: Database, value: CredentialValue) -> None:
    info = await _create(database, value)
    assert info.updated_at.tzinfo is UTC and info.created_at.tzinfo is UTC
    if value == _ENV:
        assert info == CredentialInfo(info.id, "api_key", "env", _ENV.env_name, None, None, _NOW, _NOW)
    else:
        assert info == CredentialInfo(info.id, "api_key", "encrypted", None, "demo-key", 1, _NOW, _NOW)

    async with database.transaction() as session:
        repo = CredentialRepository(session)
        missing = uuid7()
        assert await repo.get_info(missing) is None
        assert await repo.get_for_use(missing) is None
        assert await repo.get_for_use_with_version(missing) is None
        assert await repo.get_for_use(info.id) == StoredCredential(info.id, "api_key", value)
        assert await repo.get_for_use_with_version(info.id) == (
            StoredCredential(info.id, info.kind, value),
            info.updated_at,
        )


async def test_info_excludes_ciphertext_even_after_explicit_load(database: Database) -> None:
    info = await _create(database, _SECRET)
    async with database.transaction() as session:
        # 保持已加载密文的 ORM 对象存活，防止身份映射掩盖普通查询实际选择的列。
        stmt = select(Credential).where(Credential.id == info.id).options(undefer(Credential.sealed_secret))
        loaded = (await session.scalars(stmt)).one()
        assert loaded.sealed_secret == _SECRET.sealed_secret
        connection = await session.connection()
        sql: list[str] = []

        def track(_conn: Connection, _cursor: object, statement: str, *_args: object) -> None:
            sql.append(statement.lower())

        event.listen(connection.sync_connection, "before_cursor_execute", track)
        try:
            result = await CredentialRepository(session).get_info(info.id)
        finally:
            event.remove(connection.sync_connection, "before_cursor_execute", track)

        assert len(sql) == 1 and "sealed_secret" not in sql[0] and "*" not in sql[0]
        assert result == info and not hasattr(result, "sealed_secret")


@pytest.mark.parametrize("kind", ["", " api_key", "api_key\n", "api\x00key"])
async def test_invalid_kind_is_rejected_before_insert(database: Database, kind: str) -> None:
    async with database.transaction() as session:
        repo = CredentialRepository(session)
        key = uuid7()
        with pytest.raises(ValueError):
            await repo.add(credential_id=key, kind=kind, value=_SECRET, created_at=_NOW)
        assert await repo.get_info(key) is None


async def test_malformed_storage_is_not_treated_as_missing(database: Database) -> None:
    key = uuid7()
    async with database.transaction() as session:
        # 数据库 trim 默认不移除制表符，构造能通过表约束但不能解析为凭据的旧值。
        await session.execute(
            insert(Credential).values(
                id=key, kind="api_key", source="env", env_name="\tprivate-marker", created_at=_NOW, updated_at=_NOW
            )
        )
    with pytest.raises(DatabaseOperationError) as caught:
        async with database.transaction() as session:
            await CredentialRepository(session).get_for_use(key)
    assert isinstance(caught.value.__cause__, ValueError)
    assert isinstance(caught.value.__cause__, CredentialValidationError)
    assert caught.value.__cause__.error is CredentialCode.ENV_NAME_INVALID
    assert "private-marker" not in str(caught.value)


async def test_replace_source_and_reject_stale_writes(database: Database) -> None:
    first = await _create(database)
    key = first.id
    async with database.transaction() as session:
        repo = CredentialRepository(session)
        assert await repo.replace_source(first, value=_SECRET, updated_at=_LATER)
        assert await repo.get_for_use(key) == StoredCredential(key, "api_key", _SECRET)

    async with database.transaction() as session:
        repo = CredentialRepository(session)
        last = _LATER + timedelta(seconds=1)
        assert not await repo.replace_source(first, value=_ENV, updated_at=last)
        assert not await repo.delete(first)
        second = await repo.get_info(key)
        assert second == CredentialInfo(key, "api_key", "encrypted", None, "demo-key", 1, _NOW, _LATER)
        assert await repo.replace_source(second, value=_ENV, updated_at=last)
        third = await repo.get_info(key)
        assert third == CredentialInfo(key, "api_key", "env", _ENV.env_name, None, None, _NOW, last)
        assert await repo.get_for_use(key) == StoredCredential(key, "api_key", _ENV)
        assert await repo.delete(third)
        assert not await repo.delete(third)
        assert not await repo.replace_source(third, value=_SECRET, updated_at=last + timedelta(seconds=1))
        assert await repo.get_info(key) is None


async def test_whole_second_and_next_microsecond_are_distinct(database: Database) -> None:
    snapshot = await _create(database, created_at=_NOW.replace(microsecond=0))
    changed = snapshot.updated_at + timedelta(microseconds=1)
    async with database.transaction() as session:
        repo = CredentialRepository(session)
        assert await repo.replace_source(snapshot, value=_SECRET, updated_at=changed)
        assert not await repo.delete(snapshot)
        assert not await repo.replace_source(snapshot, value=_ENV, updated_at=_LATER)
        after = await repo.get_info(snapshot.id)
        assert after is not None and after.updated_at == changed
        assert await repo.get_for_use(snapshot.id) == StoredCredential(snapshot.id, snapshot.kind, _SECRET)
        assert await repo.get_for_use_with_version(snapshot.id) == (
            StoredCredential(snapshot.id, snapshot.kind, _SECRET),
            changed,
        )


async def _create_with_database_timestamp(database: Database) -> CredentialInfo:
    # 按迁移测试的方式写入，保留 SQLite CURRENT_TIMESTAMP 不含小数部分的原始格式。
    key = uuid7()
    async with database.transaction() as session:
        await session.execute(
            insert(Credential).values(
                id=key,
                kind="api_key",
                source="env",
                env_name=_ENV.env_name,
                created_at=func.current_timestamp(),
                updated_at=func.current_timestamp(),
            )
        )

    async with database.transaction() as session:
        snapshot = await CredentialRepository(session).get_info(key)
        assert snapshot is not None
        return snapshot


async def test_replace_source_with_database_timestamp(database: Database) -> None:
    snapshot = await _create_with_database_timestamp(database)
    changed = snapshot.updated_at + timedelta(microseconds=1)
    async with database.transaction() as session:
        repo = CredentialRepository(session)
        assert await repo.replace_source(snapshot, value=EnvReference("NEW_ENV"), updated_at=changed)

    async with database.transaction() as session:
        repo = CredentialRepository(session)
        # 相差一微秒也必须拒绝旧快照，不能把并发检查放宽为按秒比较。
        assert not await repo.delete(snapshot)
        assert not await repo.replace_source(snapshot, value=_SECRET, updated_at=changed + timedelta(microseconds=1))
        after = await repo.get_info(snapshot.id)
        assert after is not None and after.env_name == "NEW_ENV" and after.updated_at == changed


async def test_delete_with_database_timestamp(database: Database) -> None:
    snapshot = await _create_with_database_timestamp(database)
    async with database.transaction() as session:
        assert await CredentialRepository(session).delete(snapshot)

    async with database.transaction() as session:
        assert await CredentialRepository(session).get_info(snapshot.id) is None


@pytest.mark.parametrize(
    "invalid",
    [
        _NOW,
        _NOW - timedelta(seconds=1),
        _LATER.replace(tzinfo=None),
        datetime.fromisoformat("9999-12-31T23:59:59-01:00"),
    ],
)
async def test_invalid_write_time(database: Database, invalid: datetime) -> None:
    current = await _create(database)
    async with database.transaction() as session:
        repo = CredentialRepository(session)
        with pytest.raises(CredentialValidationError) as caught:
            await repo.replace_source(current, value=_SECRET, updated_at=invalid)
        assert caught.value.error is CredentialCode.UPDATE_TIME_INVALID
        assert await repo.get_info(current.id) == current


async def test_writes_roll_back_with_the_callers_transaction(database: Database) -> None:
    first = await _create(database, _SECRET)
    second = await _create(database)
    new_id = uuid7()
    with pytest.raises(RuntimeError, match="abort"):
        async with database.transaction() as session:
            repo = CredentialRepository(session)
            await repo.add(credential_id=new_id, kind="api_key", value=_ENV, created_at=_NOW)
            assert await repo.replace_source(first, value=EncryptedSecret("next", 2, b"mock"), updated_at=_LATER)
            assert await repo.delete(second)
            raise RuntimeError("abort")

    async with database.transaction() as session:
        repo = CredentialRepository(session)
        assert await repo.get_info(new_id) is None
        assert await repo.get_info(first.id) == first
        assert await repo.get_for_use(first.id) == StoredCredential(first.id, first.kind, _SECRET)
        assert await repo.get_info(second.id) == second


async def test_duplicate_and_referenced_credentials_preserve_original(database: Database) -> None:
    key = uuid7()
    async with database.transaction() as session:
        repo = CredentialRepository(session)
        await repo.add(credential_id=key, kind="api_key", value=_ENV, created_at=_NOW)
        current = await repo.get_info(key)
        assert current is not None
        session.add(
            Provider(
                id=uuid7(),
                name="Demo",
                protocol="chat_completions",
                base_url="https://example.test",
                auth_type="api_key",
                enabled=True,
                credential_id=key,
                created_at=_NOW,
                updated_at=_NOW,
            )
        )

    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await CredentialRepository(session).delete(current)

    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await CredentialRepository(session).add(credential_id=key, kind="api_key", value=_SECRET, created_at=_NOW)

    async with database.transaction() as session:
        assert await CredentialRepository(session).get_info(key) == current


async def test_two_writers_cannot_replace_the_same_snapshot(startup_settings: DatabaseSettings) -> None:
    # 使用两个独立的池和可提交事务，模拟两个客户端共用同一库。
    async with (
        asyncio.timeout(15),
        open_application_database(startup_settings) as first,
        open_database(startup_settings) as second,
    ):
        snapshot = await _create(first)
        barrier = asyncio.Barrier(2)

        async def replace(db: Database, value: CredentialValue) -> bool:
            async with db.transaction() as session:
                await session.connection()
                await barrier.wait()
                return await CredentialRepository(session).replace_source(snapshot, value=value, updated_at=_LATER)

        other = EnvReference("DEMO_ALTERNATE")
        async with asyncio.TaskGroup() as tasks:
            a = tasks.create_task(replace(first, _SECRET))
            b = tasks.create_task(replace(second, other))

        assert a.result() != b.result()
        expected = _SECRET if a.result() else other
        async with first.transaction() as session:
            saved = await CredentialRepository(session).get_for_use(snapshot.id)
            assert saved == StoredCredential(snapshot.id, snapshot.kind, expected)
