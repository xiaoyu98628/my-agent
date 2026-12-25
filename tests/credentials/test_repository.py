"""验证凭据仓储的密文隔离、事务边界、来源切换和并发写入。"""

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid7

import pytest
from sqlalchemy import event, func, insert, select, text, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import StatementError
from sqlalchemy.orm import undefer

from app.bootstrap.build import open_application_database
from app.config.database import DatabaseSettings
from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialValidationError
from app.credentials.persistence.models import Credential
from app.credentials.persistence.repository import CredentialRepository
from app.credentials.types import (
    CredentialInfo,
    CredentialValue,
    EncryptedSecret,
    EnvReference,
    StoredCredential,
)
from app.model_provider.persistence.models import Provider
from app.storage.codes import DatabaseCode
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseConstraintError, DatabaseOperationError
from app.storage.versioning import MAX_REVISION

pytestmark = pytest.mark.asyncio

_ENV = EnvReference("DEMO_PROVIDER_TOKEN")
_SECRET = EncryptedSecret("demo-key", 1, b"\x00\xffmock_payload\x00")
_NOW = datetime(2026, 1, 2, 12, 0, 0, 123456, tzinfo=timezone(timedelta(hours=8)))
_LATER = _NOW + timedelta(microseconds=1)


async def _create(database: Database, value: CredentialValue = _ENV, *, created_at: datetime = _NOW) -> CredentialInfo:
    key = uuid7()
    async with database.transaction() as session:
        repo = CredentialRepository(session)
        return await repo.add(key, kind="api_key", value=value, now=created_at)


@pytest.mark.parametrize("value", [_ENV, _SECRET], ids=["env", "encrypted"])
async def test_read_contract(database: Database, value: CredentialValue) -> None:
    info = await _create(database, value)
    assert info.updated_at.tzinfo is UTC and info.created_at.tzinfo is UTC
    if value == _ENV:
        assert info == CredentialInfo(info.id, "api_key", "env", _ENV.env_name, None, None, _NOW, _NOW, 1)
    else:
        assert info == CredentialInfo(info.id, "api_key", "encrypted", None, "demo-key", 1, _NOW, _NOW, 1)

    async with database.transaction() as session:
        repo = CredentialRepository(session)
        missing = uuid7()
        assert await repo.get_info(missing) is None
        assert await repo.get_for_use(missing) is None
        assert await repo.get_info(info.id) == info
        assert await repo.get_for_use(info.id) == (StoredCredential(info.id, "api_key", value), 1)


async def test_use_reads_source_and_revision_without_timestamps(database: Database) -> None:
    """使用凭据只查询一次，改动元信息列不能扩大使用时读取的字段。"""
    info = await _create(database, _SECRET)
    async with database.transaction() as session:
        connection = await session.connection()
        sql: list[str] = []

        def track(_conn: Connection, _cursor: object, statement: str, *_args: object) -> None:
            sql.append(statement.lower())

        event.listen(connection.sync_connection, "before_cursor_execute", track)
        try:
            result = await CredentialRepository(session).get_for_use(info.id)
        finally:
            event.remove(connection.sync_connection, "before_cursor_execute", track)

    assert result == (StoredCredential(info.id, info.kind, _SECRET), info.revision)
    (query,) = sql
    assert query.count("revision") == query.count("sealed_secret") == 1
    assert "created_at" not in query and "updated_at" not in query and "*" not in query


async def test_writes_return_metadata_without_selecting_ciphertext(database: Database) -> None:
    async with database.transaction() as session:
        repo = CredentialRepository(session)
        connection = await session.connection()
        statements: list[str] = []

        def track(_conn: Connection, _cursor: object, statement: str, *_args: object) -> None:
            if "credentials" in statement.lower():
                statements.append(statement.lower())

        event.listen(connection.sync_connection, "before_cursor_execute", track)
        try:
            first = await repo.add(uuid7(), kind="api_key", value=_SECRET, now=_NOW)
            second = await repo.replace_source(first, value=_ENV, now=_LATER)
        finally:
            event.remove(connection.sync_connection, "before_cursor_execute", track)

        assert second is not None and (first.revision, second.revision) == (1, 2)
        assert len(statements) == 2
        for statement in statements:
            # 写入值必须包含密文字段，但返回给调用方的列不能包含它。
            write, _, columns = statement.partition("returning")
            assert "sealed_secret" in write
            assert "revision" in columns and "sealed_secret" not in columns and "*" not in columns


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
        with pytest.raises(CredentialValidationError) as caught:
            await repo.add(credential_id=key, kind=kind, value=_SECRET, now=_NOW)
        assert caught.value.error is CredentialCode.KIND_INVALID
        assert await repo.get_info(key) is None


async def test_invalid_stored_kind_rejected_when_reading_metadata(database: Database) -> None:
    info = await _create(database)
    async with database.transaction() as session:
        # 数据库 trim 默认保留制表符，模拟绕过业务校验写入的旧数据。
        await session.execute(update(Credential).where(Credential.id == info.id).values(kind="\tprivate-marker"))

    with pytest.raises(DatabaseOperationError) as caught:
        async with database.transaction() as session:
            await CredentialRepository(session).get_info(info.id)

    assert caught.value.error is DatabaseCode.OPERATION_FAILED
    assert isinstance(caught.value.__cause__, CredentialValidationError)
    assert caught.value.__cause__.error is CredentialCode.KIND_INVALID
    assert "private-marker" not in str(caught.value)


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
        second = await repo.replace_source(first, value=_SECRET, now=_LATER)
        assert second == CredentialInfo(key, "api_key", "encrypted", None, "demo-key", 1, _NOW, _LATER, 2)
        assert await repo.get_for_use(key) == (StoredCredential(key, "api_key", _SECRET), 2)

    async with database.transaction() as session:
        repo = CredentialRepository(session)
        last = _LATER + timedelta(seconds=1)
        assert await repo.replace_source(first, value=_ENV, now=last) is None
        assert not await repo.delete(key, expected_revision=first.revision)
        assert await repo.get_info(key) == second
        third = await repo.replace_source(second, value=_ENV, now=last)
        assert third == CredentialInfo(key, "api_key", "env", _ENV.env_name, None, None, _NOW, last, 3)
        assert await repo.get_info(key) == third
        assert await repo.get_for_use(key) == (StoredCredential(key, "api_key", _ENV), 3)
        assert await repo.delete(key, expected_revision=third.revision)
        assert not await repo.delete(key, expected_revision=third.revision)
        assert await repo.replace_source(third, value=_SECRET, now=last + timedelta(seconds=1)) is None
        assert await repo.get_info(key) is None


@pytest.mark.parametrize("delta", [0, 1, -1])
async def test_revision_controls_writes_independently_of_time(database: Database, delta: int) -> None:
    snapshot = await _create(database, created_at=_NOW.replace(microsecond=0))
    changed = snapshot.updated_at + timedelta(microseconds=delta)
    async with database.transaction() as session:
        repo = CredentialRepository(session)
        saved = await repo.replace_source(snapshot, value=_SECRET, now=changed)
        assert saved is not None and saved.updated_at == changed and saved.revision == 2
        assert not await repo.delete(snapshot.id, expected_revision=snapshot.revision)
        assert await repo.replace_source(snapshot, value=_ENV, now=_LATER) is None
        assert await repo.get_info(snapshot.id) == saved
        assert await repo.get_for_use(snapshot.id) == (StoredCredential(snapshot.id, snapshot.kind, _SECRET), 2)


async def test_repository_never_increments_past_bigint_limit(database: Database) -> None:
    first = await _create(database)
    async with database.transaction() as session:
        await session.execute(update(Credential).where(Credential.id == first.id).values(revision=MAX_REVISION))
        repo = CredentialRepository(session)
        last = await repo.get_info(first.id)
        assert last is not None and last.revision == MAX_REVISION
        assert await repo.replace_source(last, value=_SECRET, now=_LATER) is None
        assert await repo.get_info(first.id) == last
        assert await repo.delete(first.id, expected_revision=last.revision)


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
        assert await repo.replace_source(snapshot, value=EnvReference("NEW_ENV"), now=changed)

    async with database.transaction() as session:
        repo = CredentialRepository(session)
        # 数据库生成的整秒时间不影响版本校验。
        assert not await repo.delete(snapshot.id, expected_revision=snapshot.revision)
        assert await repo.replace_source(snapshot, value=_SECRET, now=changed + timedelta(microseconds=1)) is None
        after = await repo.get_info(snapshot.id)
        assert after is not None and after.env_name == "NEW_ENV" and after.updated_at == changed


async def test_delete_with_database_timestamp(database: Database) -> None:
    snapshot = await _create_with_database_timestamp(database)
    async with database.transaction() as session:
        assert await CredentialRepository(session).delete(snapshot.id, expected_revision=snapshot.revision)

    async with database.transaction() as session:
        assert await CredentialRepository(session).get_info(snapshot.id) is None


@pytest.mark.parametrize(
    ("invalid", "error"),
    [
        (_LATER.replace(tzinfo=None), ValueError),
        (datetime.fromisoformat("9999-12-31T23:59:59-01:00"), OverflowError),
    ],
)
async def test_invalid_write_time(database: Database, invalid: datetime, error: type[Exception]) -> None:
    current = await _create(database)
    # 写入时间交给 UTCDateTime 校验，绑定参数失败时不能改变数据或版本。
    with pytest.raises(StatementError) as caught:
        async with database.transaction() as session:
            await CredentialRepository(session).replace_source(current, value=_SECRET, now=invalid)
    assert isinstance(caught.value.orig, error)
    async with database.transaction() as session:
        assert await CredentialRepository(session).get_info(current.id) == current


async def test_writes_roll_back_with_the_callers_transaction(database: Database) -> None:
    first = await _create(database, _SECRET)
    second = await _create(database)
    new_id = uuid7()
    with pytest.raises(RuntimeError, match="abort"):
        async with database.transaction() as session:
            repo = CredentialRepository(session)
            await repo.add(credential_id=new_id, kind="api_key", value=_ENV, now=_NOW)
            assert await repo.replace_source(first, value=EncryptedSecret("next", 2, b"mock"), now=_LATER)
            assert await repo.delete(second.id, expected_revision=second.revision)
            raise RuntimeError("abort")

    async with database.transaction() as session:
        repo = CredentialRepository(session)
        assert await repo.get_info(new_id) is None
        assert await repo.get_info(first.id) == first
        assert await repo.get_for_use(first.id) == (StoredCredential(first.id, first.kind, _SECRET), 1)
        assert await repo.get_info(second.id) == second


async def test_duplicate_and_referenced_credentials_preserve_original(database: Database) -> None:
    key = uuid7()
    async with database.transaction() as session:
        repo = CredentialRepository(session)
        await repo.add(credential_id=key, kind="api_key", value=_ENV, now=_NOW)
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
            await CredentialRepository(session).delete(current.id, expected_revision=current.revision)

    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await CredentialRepository(session).add(credential_id=key, kind="api_key", value=_SECRET, now=_NOW)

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

        async def replace(db: Database, value: CredentialValue) -> CredentialInfo | None:
            async with db.transaction() as session:
                await session.connection()
                await barrier.wait()
                return await CredentialRepository(session).replace_source(snapshot, value=value, now=_LATER)

        other = EnvReference("DEMO_ALTERNATE")
        async with asyncio.TaskGroup() as tasks:
            a = tasks.create_task(replace(first, _SECRET))
            b = tasks.create_task(replace(second, other))

        assert (a.result() is None) != (b.result() is None)
        winner = a.result() or b.result()
        assert winner is not None and winner.revision == 2
        expected = _SECRET if a.result() else other
        async with first.transaction() as session:
            repo = CredentialRepository(session)
            assert await repo.get_info(snapshot.id) == winner
            assert await repo.get_for_use(snapshot.id) == (StoredCredential(snapshot.id, snapshot.kind, expected), 2)


@pytest.mark.parametrize("value", [_ENV, _SECRET], ids=["env", "encrypted"])
async def test_metadata_rejects_invalid_source_name(database: Database, value: CredentialValue) -> None:
    info = await _create(database, value)
    column = Credential.env_name if isinstance(value, EnvReference) else Credential.key_id
    async with database.transaction() as session:
        await session.execute(update(Credential).where(Credential.id == info.id).values({column: "\tprivate-marker"}))

    with pytest.raises(DatabaseOperationError) as caught:
        async with database.transaction() as session:
            await CredentialRepository(session).get_info(info.id)
    assert caught.value.error is DatabaseCode.OPERATION_FAILED
    assert isinstance(caught.value.__cause__, CredentialValidationError)
    assert "private-marker" not in str(caught.value)


async def test_sqlite_invalid_metadata_timestamp(tmp_path: Path) -> None:
    async with open_application_database(DatabaseSettings(data_dir=tmp_path)) as database:
        info = await _create(database)
        async with database.transaction() as session:
            await session.execute(text("UPDATE credentials SET created_at = 'invalid-time'"))
        with pytest.raises(DatabaseOperationError) as caught:
            async with database.transaction() as session:
                await CredentialRepository(session).get_info(info.id)
        assert caught.value.error is DatabaseCode.OPERATION_FAILED
        assert "invalid-time" not in str(caught.value)
