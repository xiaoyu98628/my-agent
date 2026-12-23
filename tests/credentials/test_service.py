"""验证凭据服务的生命周期、运行时解析、事务边界、并发更新和引用保护。"""

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import PropertyMock, patch
from uuid import uuid7

import pytest
from pydantic import SecretStr
from sqlalchemy.exc import IntegrityError

from app.bootstrap.build import open_application_database
from app.config.database import DatabaseSettings
from app.credentials.cipher import CredentialCipher
from app.credentials.codes import CredentialCode
from app.credentials.errors import (
    CredentialEnvUnavailableError,
    CredentialError,
    CredentialKeyNotFoundError,
    CredentialValidationError,
)
from app.credentials.key_store import MasterKey, SystemKeyStore
from app.credentials.persistence.repository import CredentialRepository
from app.credentials.service import CredentialService
from app.credentials.types import EnvReference
from app.model_provider.persistence.models import Provider
from app.storage.codes import DatabaseCode
from app.storage.database import Database
from app.storage.errors import DatabaseConstraintError, DatabaseOperationError
from tests.credentials.memory_keyring import MemoryKeyring

pytestmark = pytest.mark.asyncio

_KIND = "api_key"
_ENV = EnvReference("DEMO_TOKEN")
_SECRET = SecretStr("  private-marker-测试\n")


@pytest.fixture
def service(database: Database, store: SystemKeyStore) -> CredentialService:
    return CredentialService(database, CredentialCipher(store), environment={})


async def test_environment_is_resolved_on_demand(
    database: Database, store: SystemKeyStore, backend: MemoryKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 即使进程中存在同名变量，也只能从调用方提供的映射中解析。
    monkeypatch.setenv(_ENV.env_name, "outside-scope")
    environment: dict[str, str] = {}
    service = CredentialService(database, CredentialCipher(store), environment=environment)
    info = await service.create(kind=_KIND, source=_ENV)
    assert info.source == "env" and info.env_name == _ENV.env_name
    assert info.key_id is None and info.format_version is None
    assert info.created_at == info.updated_at and info.created_at.tzinfo is UTC
    assert await service.get_info(info.id) == info
    with pytest.raises(CredentialError) as caught:
        await service.resolve(info.id, expected_kind="password")
    assert caught.value.error is CredentialCode.KIND_MISMATCH
    with pytest.raises(CredentialEnvUnavailableError) as caught:
        await service.resolve(info.id, expected_kind=_KIND)
    assert caught.value.error is CredentialCode.ENV_MISSING
    environment[_ENV.env_name] = ""
    with pytest.raises(CredentialEnvUnavailableError) as caught:
        await service.resolve(info.id, expected_kind=_KIND)
    assert caught.value.error is CredentialCode.ENV_EMPTY
    for text in ("  test-token\n", "changed"):
        environment[_ENV.env_name] = text
        result = await service.resolve(info.id, expected_kind=_KIND)
        assert isinstance(result, SecretStr) and result.get_secret_value() == text
    assert backend.writes == 0


async def test_switch_source_and_preserve_shared_key(service: CredentialService, backend: MemoryKeyring) -> None:
    original = await service.create(kind=_KIND, source=_ENV)
    other = await service.create(kind=_KIND, source=_SECRET)
    # 调用方可以使用其他时区表示同一个快照时间。
    local = original.updated_at.astimezone(timezone(timedelta(hours=8)))
    encrypted = await service.replace_source(original.id, expected_updated_at=local, source=_SECRET)
    assert encrypted.id == original.id and encrypted.kind == original.kind
    assert encrypted.created_at == original.created_at and encrypted.updated_at > original.updated_at
    assert encrypted.source == "encrypted" and encrypted.env_name is None
    assert encrypted.key_id is not None and encrypted.key_id == other.key_id
    assert encrypted == await service.get_info(original.id)
    assert "private-marker" not in repr(encrypted)
    assert await service.resolve(original.id, expected_kind=_KIND) == _SECRET

    changed = await service.replace_source(original.id, expected_updated_at=encrypted.updated_at, source=_ENV)
    assert changed.source == "env" and changed.env_name == _ENV.env_name
    assert changed.key_id is None and changed.format_version is None
    assert changed.updated_at > encrypted.updated_at
    with pytest.raises(CredentialEnvUnavailableError):
        await service.resolve(original.id, expected_kind=_KIND)
    await service.delete(original.id, expected_updated_at=changed.updated_at)
    assert await service.resolve(other.id, expected_kind=_KIND) == _SECRET
    assert backend.writes == 1


async def test_wrong_kind_rejected_before_decryption(service: CredentialService, backend: MemoryKeyring) -> None:
    info = await service.create(kind=_KIND, source=_SECRET)
    backend.entries.clear()
    with pytest.raises(CredentialError) as failed:
        await service.resolve(info.id, expected_kind="password")
    assert failed.value.error is CredentialCode.KIND_MISMATCH
    with pytest.raises(CredentialKeyNotFoundError):
        await service.resolve(info.id, expected_kind=_KIND)
    assert await service.get_info(info.id) == info
    assert backend.writes == 1


async def test_stale_and_missing_records(service: CredentialService, backend: MemoryKeyring) -> None:
    original = await service.create(kind=_KIND, source=_ENV)
    uid, version = original.id, original.updated_at
    current = await service.replace_source(uid, expected_updated_at=version, source=EnvReference("OTHER"))
    with pytest.raises(CredentialError) as stale:
        await service.replace_source(uid, expected_updated_at=version, source=_SECRET)
    assert stale.value.error is CredentialCode.CONFLICT
    with pytest.raises(CredentialError) as failed:
        await service.delete(uid, expected_updated_at=version)
    assert failed.value.error is CredentialCode.CONFLICT
    assert await service.get_info(uid) == current

    await service.delete(uid, expected_updated_at=current.updated_at)
    with pytest.raises(CredentialError) as missing:
        await service.get_info(uid)
    assert missing.value.error is CredentialCode.NOT_FOUND
    with pytest.raises(CredentialError) as missing:
        await service.resolve(uid, expected_kind=_KIND)
    assert missing.value.error is CredentialCode.NOT_FOUND
    with pytest.raises(CredentialError) as stale:
        await service.delete(uid, expected_updated_at=current.updated_at)
    assert stale.value.error is CredentialCode.CONFLICT
    with pytest.raises(CredentialError) as failed:
        await service.replace_source(uid, expected_updated_at=current.updated_at, source=_SECRET)
    assert failed.value.error is CredentialCode.CONFLICT
    assert backend.writes == 0


async def test_naive_snapshot_rejected(service: CredentialService) -> None:
    info = await service.create(kind=_KIND, source=_ENV)
    naive = info.updated_at.replace(tzinfo=None)
    with pytest.raises(CredentialValidationError) as caught:
        await service.delete(info.id, expected_updated_at=naive)
    assert caught.value.error is CredentialCode.SNAPSHOT_NAIVE
    with pytest.raises(CredentialValidationError) as caught:
        await service.replace_source(info.id, expected_updated_at=naive, source=_SECRET)
    assert caught.value.error is CredentialCode.SNAPSHOT_NAIVE
    assert await service.get_info(info.id) == info


@pytest.mark.parametrize("operation", ["delete", "replace_source"])
@pytest.mark.parametrize(
    "stamp",
    ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"],
    ids=["below-utc-min", "above-utc-max"],
)
async def test_unrepresentable_snapshot_time(
    service: CredentialService, database: Database, operation: str, stamp: str
) -> None:
    info = await service.create(kind=_KIND, source=_ENV)
    expected = datetime.fromisoformat(stamp)

    # 本地时间合法，但换算到 UTC 时会越界，应在开启事务前拒绝。
    with (
        patch.object(Database, "transaction", wraps=database.transaction) as transaction,
        pytest.raises(ValueError) as caught,
    ):
        if operation == "delete":
            await service.delete(info.id, expected_updated_at=expected)
        else:
            await service.replace_source(info.id, expected_updated_at=expected, source=EnvReference("OTHER"))

    assert isinstance(caught.value, CredentialValidationError)
    assert caught.value.error is CredentialCode.SNAPSHOT_RANGE
    assert isinstance(caught.value.__cause__, OverflowError)
    transaction.assert_not_called()
    assert await service.get_info(info.id) == info


async def test_cancelled_decryption_leaves_connection_available(
    startup_settings: DatabaseSettings, store: SystemKeyStore
) -> None:
    async with asyncio.timeout(10), open_application_database(startup_settings) as db:
        service = CredentialService(db, CredentialCipher(store), environment={})
        info = await service.create(kind=_KIND, source=_SECRET)
        waiting = asyncio.Event()

        async def wait_for_access(key_id: str) -> MasterKey:
            assert key_id == info.key_id
            waiting.set()
            await asyncio.Event().wait()
            raise AssertionError("等待授权的操作应收到取消信号")

        with patch.object(store, "for_decryption", side_effect=wait_for_access):
            task = asyncio.create_task(service.resolve(info.id, expected_kind=_KIND))
            try:
                await waiting.wait()
                assert await service.get_info(info.id) == info
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            assert task.cancelled()

        assert await service.resolve(info.id, expected_kind=_KIND) == _SECRET


async def test_monotonic_version_on_clock_rollback(database: Database, service: CredentialService) -> None:
    uid = uuid7()
    future = datetime(2099, 1, 1, tzinfo=UTC)
    async with database.transaction() as session:
        await CredentialRepository(session).add(credential_id=uid, kind=_KIND, value=_ENV, created_at=future)
    updated = await service.replace_source(uid, expected_updated_at=future, source=EnvReference("OTHER"))
    assert updated.updated_at == future + timedelta(microseconds=1)
    with pytest.raises(CredentialError) as failed:
        await service.delete(uid, expected_updated_at=future)
    assert failed.value.error is CredentialCode.CONFLICT


async def test_failed_readback_rolls_back_writes(service: CredentialService) -> None:
    uid = uuid7()
    with (
        patch("app.credentials.service.uuid7", return_value=uid),
        patch.object(CredentialRepository, "get_info", return_value=None),
        pytest.raises(DatabaseOperationError),
    ):
        await service.create(kind=_KIND, source=_ENV)
    with pytest.raises(CredentialError) as failed:
        await service.get_info(uid)
    assert failed.value.error is CredentialCode.NOT_FOUND

    initial = await service.create(kind=_KIND, source=_ENV)
    with (
        patch.object(CredentialRepository, "get_info", side_effect=[initial, None]),
        pytest.raises(DatabaseOperationError),
    ):
        await service.replace_source(initial.id, expected_updated_at=initial.updated_at, source=EnvReference("OTHER"))
    assert await service.get_info(initial.id) == initial


async def test_referenced_credential_cannot_be_deleted(
    startup_settings: DatabaseSettings, store: SystemKeyStore
) -> None:
    # 在实际迁移创建的表上验证外键名称、异常链和回滚后的数据。
    async with open_application_database(startup_settings) as db:
        service = CredentialService(db, CredentialCipher(store), environment={})
        info = await service.create(kind=_KIND, source=_SECRET)
        async with db.transaction() as session:
            session.add(
                Provider(
                    id=uuid7(),
                    name="Demo",
                    protocol="chat_completions",
                    base_url="https://example.test",
                    auth_type="api_key",
                    enabled=True,
                    credential_id=info.id,
                    created_at=info.created_at,
                    updated_at=info.updated_at,
                )
            )
        with pytest.raises(CredentialError) as caught:
            await service.delete(info.id, expected_updated_at=info.updated_at)
        assert caught.value.error is CredentialCode.IN_USE
        assert isinstance(caught.value.__cause__, DatabaseConstraintError)
        assert await service.get_info(info.id) == info
        assert await service.resolve(info.id, expected_kind=_KIND) == _SECRET


async def test_unrelated_constraint_is_not_reference_error(service: CredentialService) -> None:
    info = await service.create(kind=_KIND, source=_ENV)
    with (
        patch("app.credentials.service.uuid7", return_value=info.id),
        pytest.raises(DatabaseConstraintError) as duplicate,
    ):
        await service.create(kind=_KIND, source=_ENV)
    # 将真实的非外键约束错误注入删除路径，确认原始异常未经改写。
    with (
        patch.object(CredentialRepository, "delete", side_effect=duplicate.value),
        pytest.raises(DatabaseConstraintError) as caught,
    ):
        await service.delete(info.id, expected_updated_at=info.updated_at)
    assert caught.value is duplicate.value
    assert await service.get_info(info.id) == info


async def test_concurrent_edit_while_waiting_for_key(startup_settings: DatabaseSettings, store: SystemKeyStore) -> None:
    async with asyncio.timeout(10), open_application_database(startup_settings) as db:
        service = CredentialService(db, CredentialCipher(store), environment={})
        info = await service.create(kind=_KIND, source=_ENV)
        ready, resume = asyncio.Event(), asyncio.Event()
        load_key = store.for_encryption

        async def delayed_key() -> MasterKey:
            ready.set()
            await resume.wait()
            return await load_key()

        # 授权等待期间不能占用 SQLite 的唯一连接。等待结束后需再检查写入条件。
        with patch.object(store, "for_encryption", side_effect=delayed_key):
            pending = asyncio.create_task(
                service.replace_source(info.id, expected_updated_at=info.updated_at, source=_SECRET)
            )
            try:
                await ready.wait()
                winner = await service.replace_source(
                    info.id, expected_updated_at=info.updated_at, source=EnvReference("NEWER")
                )
                resume.set()
                with pytest.raises(CredentialError) as failed:
                    await pending
                assert failed.value.error is CredentialCode.CONFLICT
            finally:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

        assert await service.get_info(info.id) == winner


async def test_unknown_constraint_preserves_original_error(service: CredentialService) -> None:
    info = await service.create(kind=_KIND, source=_ENV)
    error = DatabaseConstraintError(DatabaseCode.CONSTRAINT_VIOLATION)
    error.__cause__ = IntegrityError(None, None, RuntimeError("private-marker"))
    with (
        patch.object(IntegrityError, "driver_exception", new_callable=PropertyMock, side_effect=ValueError),
        patch.object(CredentialRepository, "delete", side_effect=error),
        pytest.raises(DatabaseConstraintError) as caught,
    ):
        await service.delete(info.id, expected_updated_at=info.updated_at)
    assert caught.value is error
    assert await service.get_info(info.id) == info


@pytest.mark.parametrize("source", [_ENV, _SECRET])
async def test_unencodable_kind_is_rejected_for_both_sources(
    service: CredentialService, backend: MemoryKeyring, source: EnvReference | SecretStr
) -> None:
    with pytest.raises(CredentialValidationError) as caught:
        await service.create(kind="private-marker\ud800", source=source)
    assert caught.value.error is CredentialCode.KIND_INVALID
    assert "private-marker" not in str(caught.value)
    assert backend.writes == 0
