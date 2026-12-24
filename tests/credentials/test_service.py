"""验证凭据服务的生命周期、运行时解析、事务边界、并发更新和引用保护。"""

import asyncio
from datetime import UTC, datetime
from unittest.mock import PropertyMock, patch
from uuid import UUID, uuid7

import pytest
from pydantic import SecretStr
from sqlalchemy import event, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from app.bootstrap.build import open_application_database
from app.config.database import DatabaseSettings
from app.credentials.cipher import CredentialCipher
from app.credentials.codes import CredentialCode
from app.credentials.errors import (
    CredentialEnvUnavailableError,
    CredentialError,
    CredentialKeyNotFoundError,
    CredentialKeyringError,
    CredentialValidationError,
)
from app.credentials.key_store import MasterKey, SystemKeyStore
from app.credentials.persistence.models import Credential
from app.credentials.persistence.repository import CredentialRepository
from app.credentials.service import CredentialService
from app.credentials.types import CredentialInput, EnvReference
from app.model_provider.persistence.models import Provider
from app.storage.codes import DatabaseCode
from app.storage.database import Database
from app.storage.errors import DatabaseConstraintError, DatabaseOperationError
from app.storage.versioning import MAX_REVISION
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
    assert original.revision == other.revision == 1
    encrypted = await service.replace_source(original.id, expected_revision=original.revision, source=_SECRET)
    assert encrypted.id == original.id and encrypted.kind == original.kind
    assert encrypted.created_at == original.created_at and encrypted.revision == 2
    assert encrypted.source == "encrypted" and encrypted.env_name is None
    assert encrypted.key_id is not None and encrypted.key_id == other.key_id
    assert encrypted == await service.get_info(original.id)
    assert "private-marker" not in repr(encrypted)
    assert await service.resolve(original.id, expected_kind=_KIND) == _SECRET

    changed = await service.replace_source(original.id, expected_revision=encrypted.revision, source=_ENV)
    assert changed.source == "env" and changed.env_name == _ENV.env_name
    assert changed.key_id is None and changed.format_version is None
    assert changed.revision == 3
    with pytest.raises(CredentialEnvUnavailableError):
        await service.resolve(original.id, expected_kind=_KIND)
    await service.delete(original.id, expected_revision=changed.revision)
    assert await service.resolve(other.id, expected_kind=_KIND) == _SECRET
    assert backend.writes == 1


@pytest.mark.parametrize("kind", ["", " api_key", "private-marker\x00key", "private-marker\ud800"])
async def test_invalid_expected_kind_rejected_before_lookup(service: CredentialService, kind: str) -> None:
    with patch.object(Database, "transaction") as transaction, pytest.raises(CredentialValidationError) as caught:
        await service.resolve(uuid7(), expected_kind=kind)

    transaction.assert_not_called()
    assert caught.value.error is CredentialCode.KIND_INVALID
    assert "private-marker" not in str(caught.value)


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


@pytest.mark.parametrize("source", [_ENV, _SECRET], ids=["env", "encrypted"])
async def test_resolve_rejects_invalid_stored_kind(
    database: Database, service: CredentialService, source: CredentialInput
) -> None:
    info = await service.create(kind=_KIND, source=source)
    async with database.transaction() as session:
        await session.execute(update(Credential).where(Credential.id == info.id).values(kind="\tprivate-marker"))

    # 记录本身损坏与调用方要求的类型不匹配是两种不同的错误。
    with patch.object(CredentialCipher, "decrypt") as decrypt, pytest.raises(DatabaseOperationError) as caught:
        await service.resolve(info.id, expected_kind=_KIND)

    decrypt.assert_not_awaited()
    assert caught.value.error is DatabaseCode.OPERATION_FAILED
    assert isinstance(caught.value.__cause__, CredentialValidationError)
    assert caught.value.__cause__.error is CredentialCode.KIND_INVALID
    assert "private-marker" not in str(caught.value)


@pytest.mark.parametrize("source", [EnvReference("OTHER"), _SECRET], ids=["env", "encrypted"])
async def test_invalid_stored_kind_prevents_source_replacement(
    database: Database, service: CredentialService, source: CredentialInput
) -> None:
    info = await service.create(kind=_KIND, source=_ENV)
    async with database.transaction() as session:
        await session.execute(update(Credential).where(Credential.id == info.id).values(kind="\tapi_key"))

    with patch.object(CredentialCipher, "encrypt") as encrypt, pytest.raises(DatabaseOperationError) as caught:
        await service.replace_source(info.id, expected_revision=info.revision, source=source)

    encrypt.assert_not_awaited()
    assert caught.value.error is DatabaseCode.OPERATION_FAILED
    # get_info 也会拒绝该记录，直接核对数据库中的来源和版本。
    async with database.transaction() as session:
        stmt = select(Credential.source, Credential.env_name, Credential.revision).where(Credential.id == info.id)
        assert (await session.execute(stmt)).one() == ("env", _ENV.env_name, info.revision)


async def test_stale_and_missing_records(service: CredentialService, backend: MemoryKeyring) -> None:
    original = await service.create(kind=_KIND, source=_ENV)
    uid, revision = original.id, original.revision
    current = await service.replace_source(uid, expected_revision=revision, source=EnvReference("OTHER"))
    with pytest.raises(CredentialError) as stale:
        await service.replace_source(uid, expected_revision=revision, source=_SECRET)
    assert stale.value.error is CredentialCode.CONFLICT
    with pytest.raises(CredentialError) as failed:
        await service.delete(uid, expected_revision=revision)
    assert failed.value.error is CredentialCode.CONFLICT
    assert await service.get_info(uid) == current

    await service.delete(uid, expected_revision=current.revision)
    with pytest.raises(CredentialError) as missing:
        await service.get_info(uid)
    assert missing.value.error is CredentialCode.NOT_FOUND
    with pytest.raises(CredentialError) as missing:
        await service.resolve(uid, expected_kind=_KIND)
    assert missing.value.error is CredentialCode.NOT_FOUND
    with pytest.raises(CredentialError) as stale:
        await service.delete(uid, expected_revision=current.revision)
    assert stale.value.error is CredentialCode.CONFLICT
    with pytest.raises(CredentialError) as failed:
        await service.replace_source(uid, expected_revision=current.revision, source=_SECRET)
    assert failed.value.error is CredentialCode.CONFLICT
    assert backend.writes == 0


@pytest.mark.parametrize("value", [False, True, 0, -1, 1.0, "1", None, 2**63, datetime(2026, 1, 1, tzinfo=UTC)])
async def test_invalid_revision_rejected_before_io(service: CredentialService, value: int) -> None:
    uid = uuid7()
    with patch.object(Database, "transaction") as transaction, patch.object(CredentialCipher, "encrypt") as encrypt:
        with pytest.raises(CredentialValidationError) as delete:
            await service.delete(uid, expected_revision=value)
        with pytest.raises(CredentialValidationError) as replace:
            await service.replace_source(uid, expected_revision=value, source=_SECRET)

        assert delete.value.error is replace.value.error is CredentialCode.REVISION_INVALID
        transaction.assert_not_called()
        encrypt.assert_not_called()


@pytest.mark.parametrize("uid", [None, 1, "00000000-0000-0000-0000-000000000001"])
async def test_invalid_id_rejected_before_io(service: CredentialService, uid: UUID) -> None:
    with patch.object(Database, "transaction") as transaction:
        with pytest.raises(CredentialValidationError) as read:
            await service.get_info(uid)
        with pytest.raises(CredentialValidationError) as resolve:
            await service.resolve(uid, expected_kind=_KIND)
        with pytest.raises(CredentialValidationError) as replace:
            await service.replace_source(uid, expected_revision=1, source=_SECRET)
        with pytest.raises(CredentialValidationError) as delete:
            await service.delete(uid, expected_revision=1)

        for failure in (read, resolve, replace, delete):
            assert failure.value.error is CredentialCode.ID_INVALID
        transaction.assert_not_called()


async def test_last_revision_allows_resolve_and_delete_but_no_replacement(
    database: Database, service: CredentialService, store: SystemKeyStore
) -> None:
    info = await service.create(kind=_KIND, source=_ENV)
    async with database.transaction() as session:
        await session.execute(update(Credential).where(Credential.id == info.id).values(revision=2**63 - 2))

    last = await service.replace_source(info.id, expected_revision=2**63 - 2, source=_SECRET)
    assert last.revision == MAX_REVISION == 2**63 - 1
    assert last.format_version == 1
    with patch.object(store, "for_encryption") as key, pytest.raises(CredentialError) as caught:
        await service.replace_source(info.id, expected_revision=last.revision, source=_SECRET)
    assert caught.value.error is CredentialCode.CONFLICT
    key.assert_not_called()
    assert await service.get_info(info.id) == last
    assert await service.resolve(info.id, expected_kind=_KIND) == _SECRET
    await service.delete(info.id, expected_revision=last.revision)
    with pytest.raises(CredentialError) as missing:
        await service.get_info(info.id)
    assert missing.value.error is CredentialCode.NOT_FOUND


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


@pytest.mark.parametrize("cancelled", [False, True], ids=["locked", "cancelled"])
async def test_interrupted_replacement_preserves_secret_and_allows_retry(
    service: CredentialService, store: SystemKeyStore, cancelled: bool
) -> None:
    initial = await service.create(kind=_KIND, source=_SECRET)
    replacement = SecretStr("test-replacement")
    failure = asyncio.CancelledError() if cancelled else CredentialKeyringError(CredentialCode.KEYRING_LOCKED)

    # 预检查已通过，但获取加密密钥时失败。此时不应消耗版本或覆盖原密文。
    with patch.object(store, "for_encryption", side_effect=failure), pytest.raises(type(failure)) as caught:
        await service.replace_source(initial.id, expected_revision=initial.revision, source=replacement)
    assert caught.value is failure
    assert await service.get_info(initial.id) == initial
    assert await service.resolve(initial.id, expected_kind=_KIND) == _SECRET

    saved = await service.replace_source(initial.id, expected_revision=initial.revision, source=replacement)
    assert saved.revision == initial.revision + 1
    assert await service.resolve(initial.id, expected_kind=_KIND) == replacement


async def test_revision_advances_even_when_clock_moves_back(service: CredentialService) -> None:
    initial = await service.create(kind=_KIND, source=_ENV)
    earlier = datetime(2000, 1, 1, tzinfo=UTC)
    with patch("app.credentials.service.datetime") as clock:
        clock.now.return_value = earlier
        updated = await service.replace_source(initial.id, expected_revision=initial.revision, source=_ENV)

    assert updated.created_at == initial.created_at
    assert updated.updated_at == earlier < initial.updated_at
    assert updated.revision == initial.revision + 1
    with pytest.raises(CredentialError) as failed:
        await service.delete(initial.id, expected_revision=initial.revision)
    assert failed.value.error is CredentialCode.CONFLICT
    assert await service.get_info(initial.id) == updated


async def test_failed_returning_mapping_rolls_back_writes(service: CredentialService) -> None:
    # RETURNING 已执行写入，构造返回对象失败时仍应回滚整个事务。
    uid = uuid7()
    path = "app.credentials.persistence.repository.CredentialInfo"
    with (
        patch("app.credentials.service.uuid7", return_value=uid),
        patch(path, side_effect=RuntimeError("读取失败")),
        pytest.raises(RuntimeError, match="读取失败"),
    ):
        await service.create(kind=_KIND, source=_ENV)
    with pytest.raises(CredentialError) as failed:
        await service.get_info(uid)
    assert failed.value.error is CredentialCode.NOT_FOUND

    initial = await service.create(kind=_KIND, source=_ENV)
    with (
        patch(path, side_effect=[initial, RuntimeError("读取失败")]),
        pytest.raises(RuntimeError, match="读取失败"),
    ):
        await service.replace_source(initial.id, expected_revision=initial.revision, source=EnvReference("OTHER"))
    assert await service.get_info(initial.id) == initial


@pytest.mark.parametrize("stale", [False, True], ids=["current", "stale"])
async def test_delete_uses_one_conditional_statement(
    database: Database, service: CredentialService, stale: bool
) -> None:
    initial = await service.create(kind=_KIND, source=_ENV)
    current = await service.replace_source(initial.id, expected_revision=initial.revision, source=_SECRET)
    async with database.transaction() as session:
        engine = (await session.connection()).sync_engine

    statements: list[str] = []

    def observe(_conn: Connection, _cursor: object, statement: str, *_args: object) -> None:
        # 只检查凭据表上的业务语句，不收集绑定参数。
        if "credentials" in statement.lower():
            statements.append(" ".join(statement.lower().split()))

    event.listen(engine, "before_cursor_execute", observe)
    try:
        if stale:
            with pytest.raises(CredentialError) as failed:
                await service.delete(initial.id, expected_revision=initial.revision)
            assert failed.value.error is CredentialCode.CONFLICT
        else:
            await service.delete(current.id, expected_revision=current.revision)
    finally:
        event.remove(engine, "before_cursor_execute", observe)

    (statement,) = statements
    assert statement.startswith("delete ")
    predicate = statement.partition(" where ")[2].partition(" returning ")[0]
    assert "revision" in predicate and "updated_at" not in predicate
    assert "sealed_secret" not in statement

    if stale:
        assert await service.get_info(initial.id) == current
    else:
        with pytest.raises(CredentialError) as missing:
            await service.get_info(current.id)
        assert missing.value.error is CredentialCode.NOT_FOUND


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
        current = await service.replace_source(info.id, expected_revision=info.revision, source=_SECRET)
        # 过期删除匹配不到行，只有当前版本才会触发外键限制。
        with pytest.raises(CredentialError) as stale:
            await service.delete(info.id, expected_revision=info.revision)
        assert stale.value.error is CredentialCode.CONFLICT
        with pytest.raises(CredentialError) as caught:
            await service.delete(info.id, expected_revision=current.revision)
        assert caught.value.error is CredentialCode.IN_USE
        assert isinstance(caught.value.__cause__, DatabaseConstraintError)
        assert await service.get_info(info.id) == current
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
        await service.delete(info.id, expected_revision=info.revision)
    assert caught.value is duplicate.value
    assert await service.get_info(info.id) == info


@pytest.mark.parametrize("change", ["replace", "delete"])
async def test_concurrent_edit_while_waiting_for_key(
    startup_settings: DatabaseSettings, store: SystemKeyStore, change: str
) -> None:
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
                service.replace_source(info.id, expected_revision=info.revision, source=_SECRET)
            )
            try:
                await ready.wait()
                if change == "delete":
                    await service.delete(info.id, expected_revision=info.revision)
                    winner = None
                else:
                    winner = await service.replace_source(
                        info.id, expected_revision=info.revision, source=EnvReference("NEWER")
                    )
                resume.set()
                with pytest.raises(CredentialError) as failed:
                    await pending
                assert failed.value.error is CredentialCode.CONFLICT
            finally:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

        if winner is None:
            with pytest.raises(CredentialError) as missing:
                await service.get_info(info.id)
            assert missing.value.error is CredentialCode.NOT_FOUND
        else:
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
        await service.delete(info.id, expected_revision=info.revision)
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
