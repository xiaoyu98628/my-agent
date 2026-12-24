"""使用独立连接池验证 SQLite 和 PostgreSQL 上凭据解析期间的并发修改与版本复查。"""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic import SecretStr
from sqlalchemy import event
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession

from app.bootstrap.build import open_application_database
from app.config.database import DatabaseSettings
from app.credentials.cipher import CredentialCipher
from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialError
from app.credentials.key_store import MasterKey, SystemKeyStore
from app.credentials.persistence.repository import CredentialRepository
from app.credentials.service import CredentialService
from app.credentials.types import CredentialInfo, EnvReference
from app.storage.codes import DatabaseCode
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseOperationError

pytestmark = pytest.mark.asyncio

_KIND = "api_key"
_OLD = SecretStr("test-original")
_NEW = SecretStr("test-replacement")
_ENV = EnvReference("TEST_CREDENTIAL")
_ENV_VALUE = SecretStr("test-from-environment")


@pytest_asyncio.fixture
async def databases(startup_settings: DatabaseSettings) -> AsyncIterator[tuple[Database, Database]]:
    # 两个池共用同一个临时库或随机 schema。限制读池为单连接，避免空闲连接掩盖事务泄漏。
    settings = startup_settings
    if settings.postgresql is not None:
        single = settings.postgresql.model_copy(update={"pool_size": 1, "max_overflow": 0})
        settings = settings.model_copy(update={"postgresql": single})

    async with open_application_database(settings) as first, open_database(startup_settings) as second:
        yield first, second


def _service(db: Database, store: SystemKeyStore) -> CredentialService:
    return CredentialService(db, CredentialCipher(store), environment={_ENV.env_name: _ENV_VALUE.get_secret_value()})


@asynccontextmanager
async def _paused_decryption(
    reader: CredentialService, store: SystemKeyStore, info: CredentialInfo
) -> AsyncGenerator[tuple[asyncio.Task[SecretStr], asyncio.Event]]:
    entered, resume = asyncio.Event(), asyncio.Event()
    load = store.for_decryption

    async def delayed_key(key_id: str) -> MasterKey:
        entered.set()
        await resume.wait()
        return await load(key_id)

    # 只延迟授权，仍使用内存密钥库和真实密文完成解密。
    with patch.object(store, "for_decryption", side_effect=delayed_key) as fetch:
        async with asyncio.timeout(15):
            task = asyncio.create_task(reader.resolve(info.id, expected_kind=info.kind))
            try:
                await entered.wait()
                assert await reader.get_info(info.id) == info
                yield task, resume
                fetch.assert_awaited_once_with(info.key_id)
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("change", ["delete", "encrypted", "env", "restore"])
async def test_committed_change_rejects_inflight_secret(
    databases: tuple[Database, Database], store: SystemKeyStore, change: str
) -> None:
    first, second = databases
    reader, writer = _service(first, store), _service(second, store)
    initial = await reader.create(kind=_KIND, source=_OLD)

    async with _paused_decryption(reader, store, initial) as (pending, resume):
        if change == "delete":
            await writer.delete(initial.id, expected_revision=initial.revision)
        else:
            updated = await writer.replace_source(
                initial.id, expected_revision=initial.revision, source=_ENV if change == "env" else _NEW
            )
            assert updated.revision == initial.revision + 1
            if change != "env":
                # 两次加密使用同一把主密钥，单独比较 key_id 无法识别替换。
                assert updated.key_id == initial.key_id
            if change == "restore":
                restored = await writer.replace_source(initial.id, expected_revision=updated.revision, source=_OLD)
                assert restored.revision == updated.revision + 1

        # 只有写事务成功提交后才允许解密继续，禁止返回旧值或自动改用新值。
        resume.set()
        with pytest.raises(CredentialError) as failed:
            await pending
        assert failed.value.error is CredentialCode.CONFLICT

    if change == "delete":
        with pytest.raises(CredentialError) as failed:
            await reader.resolve(initial.id, expected_kind=_KIND)
        assert failed.value.error is CredentialCode.NOT_FOUND
    else:
        expected = {"encrypted": _NEW, "env": _ENV_VALUE, "restore": _OLD}
        assert await reader.resolve(initial.id, expected_kind=_KIND) == expected[change]


async def test_revision_alone_detects_replacement_during_decryption(
    databases: tuple[Database, Database], store: SystemKeyStore
) -> None:
    first, second = databases
    reader, writer = _service(first, store), _service(second, store)
    initial = await reader.create(kind=_KIND, source=_OLD)

    async with _paused_decryption(reader, store, initial) as (pending, resume):
        # 固定写入时间并复用主密钥，让两份元信息只有版本号不同。
        with patch("app.credentials.service.datetime") as clock:
            clock.now.return_value = initial.updated_at
            updated = await writer.replace_source(initial.id, expected_revision=initial.revision, source=_NEW)
        assert updated == replace(initial, revision=initial.revision + 1)

        resume.set()
        with pytest.raises(CredentialError) as failed:
            await pending
        assert failed.value.error is CredentialCode.CONFLICT

    assert await reader.resolve(initial.id, expected_kind=_KIND) == _NEW


@pytest.mark.parametrize("change", ["unchanged", "other", "rollback"])
async def test_unchanged_version_allows_inflight_secret(
    databases: tuple[Database, Database], store: SystemKeyStore, change: str
) -> None:
    first, second = databases
    reader, writer = _service(first, store), _service(second, store)
    initial = await reader.create(kind=_KIND, source=_OLD)

    async with _paused_decryption(reader, store, initial) as (pending, resume):
        if change == "other":
            other = await writer.create(kind=_KIND, source=_NEW)
            assert other.key_id == initial.key_id and other.id != initial.id
        elif change == "rollback":
            with pytest.raises(RuntimeError, match="撤销删除"):
                async with second.transaction() as session:
                    assert await CredentialRepository(session).delete(initial.id, expected_revision=initial.revision)
                    raise RuntimeError("撤销删除")

        resume.set()
        assert await pending == _OLD
    assert await reader.get_info(initial.id) == initial


@pytest.mark.parametrize("change", ["delete", "encrypted", "restore"])
async def test_env_reference_changed_after_read_is_rejected(
    databases: tuple[Database, Database], store: SystemKeyStore, change: str
) -> None:
    first, second = databases
    reader, writer = _service(first, store), _service(second, store)
    initial = await reader.create(kind=_KIND, source=_ENV)
    transaction = Database.transaction
    entered, resume = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def pause_after_read(db: Database) -> AsyncGenerator[AsyncSession]:
        async with transaction(db) as session:
            yield session
        # 环境变量读取是同步操作，在读侧首次释放事务后暂停，写侧使用独立事务。
        if db is first and not entered.is_set():
            entered.set()
            await resume.wait()

    async with asyncio.timeout(15):
        with patch.object(Database, "transaction", pause_after_read):
            pending = asyncio.create_task(reader.resolve(initial.id, expected_kind=_KIND))
            try:
                await entered.wait()
                if change == "delete":
                    await writer.delete(initial.id, expected_revision=initial.revision)
                else:
                    updated = await writer.replace_source(initial.id, expected_revision=initial.revision, source=_NEW)
                    if change == "restore":
                        # 换回完全相同的环境变量名，只有版本能区分这两份存储内容。
                        restored = await writer.replace_source(
                            initial.id, expected_revision=updated.revision, source=_ENV
                        )
                        assert restored.env_name == initial.env_name and restored.revision == initial.revision + 2
                resume.set()
                with pytest.raises(CredentialError) as failed:
                    await pending
                assert failed.value.error is CredentialCode.CONFLICT
            finally:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    if change == "delete":
        with pytest.raises(CredentialError) as failed:
            await reader.resolve(initial.id, expected_kind=_KIND)
        assert failed.value.error is CredentialCode.NOT_FOUND
    else:
        assert await reader.resolve(initial.id, expected_kind=_KIND) == (_NEW if change == "encrypted" else _ENV_VALUE)


@pytest.mark.parametrize("source", [_ENV, _OLD], ids=["env", "encrypted"])
async def test_version_read_and_metadata_only_recheck(
    databases: tuple[Database, Database], store: SystemKeyStore, source: EnvReference | SecretStr
) -> None:
    first, _ = databases
    service = _service(first, store)
    info = await service.create(kind=_KIND, source=source)
    async with first.transaction() as session:
        engine = (await session.connection()).sync_engine
    queries: list[str] = []

    def observe(_conn: Connection, _cursor: object, sql: str, *_args: object) -> None:
        if sql.lstrip().upper().startswith("SELECT") and "credentials" in sql.lower():
            queries.append(sql.lower())

    event.listen(engine, "before_cursor_execute", observe)
    try:
        result = await service.resolve(info.id, expected_kind=_KIND)
    finally:
        event.remove(engine, "before_cursor_execute", observe)

    assert result == (_ENV_VALUE if source == _ENV else _OLD)
    assert len(queries) == 2
    assert "sealed_secret" in queries[0] and "revision" in queries[0]
    assert "revision" in queries[1] and "sealed_secret" not in queries[1] and "*" not in queries[1]


@pytest.mark.parametrize("source", [_ENV, _OLD], ids=["env", "encrypted"])
async def test_failed_recheck_never_returns_secret(
    databases: tuple[Database, Database], store: SystemKeyStore, source: EnvReference | SecretStr
) -> None:
    first, _ = databases
    service = _service(first, store)
    info = await service.create(kind=_KIND, source=source)
    failure = DatabaseOperationError(DatabaseCode.OPERATION_FAILED, detail="复查失败")
    with (
        patch.object(CredentialRepository, "get_info", side_effect=failure),
        pytest.raises(DatabaseOperationError) as exc,
    ):
        await service.resolve(info.id, expected_kind=_KIND)
    assert exc.value is failure
