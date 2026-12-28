"""验证供应商管理的配置、关联、分页、并发写入和应用生命周期。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid7

import pytest
from pydantic import SecretStr
from sqlalchemy import Update, event, text, update
from sqlalchemy.engine import Connection

from app.bootstrap.build import open_application, open_application_database
from app.bootstrap.model_registry import load_model_metadata
from app.config.database import DatabaseSettings
from app.config.settings import Settings
from app.credentials.cipher import CredentialCipher
from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialError
from app.credentials.key_store import SystemKeyStore
from app.credentials.service import CredentialService
from app.credentials.types import CredentialInfo, EnvReference
from app.model_provider.codes import ProviderCode
from app.model_provider.errors import ProviderError, ProviderValidationError
from app.model_provider.persistence.models import Model, Provider
from app.model_provider.persistence.provider_repository import ProviderRepository
from app.model_provider.provider_service import ProviderService
from app.model_provider.provider_types import ProviderInfo, ProviderInput
from app.storage.codes import DatabaseCode
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseConstraintError, DatabaseError, DatabaseOperationError
from tests.credentials.memory_keyring import MemoryKeyring

_DRAFT = ProviderInput(name="测试连接", base_url="https://gateway.example.test/v1")
_ENV = EnvReference("DEMO_TOKEN")


def _make_credentials(database: Database, tmp_path: Path) -> CredentialService:
    backend = MemoryKeyring()
    store = SystemKeyStore(tmp_path, backend_factory=lambda: backend)
    return CredentialService(database, CredentialCipher(store), environment={})


@pytest.fixture
def credentials(database: Database, tmp_path: Path) -> CredentialService:
    return _make_credentials(database, tmp_path)


@pytest.fixture
def providers(database: Database, credentials: CredentialService) -> ProviderService:
    return ProviderService(database, credentials)


@pytest.mark.asyncio
async def test_provider_name_write_limit_preserves_legacy_reads(database: Database, providers: ProviderService) -> None:
    config = replace(_DRAFT, name="源" * 256)
    legacy = replace(config, name=config.name + "字")
    with pytest.raises(ProviderValidationError) as creating:
        await providers.create(legacy)
    assert creating.value.error is ProviderCode.INVALID
    item = await providers.create(config)
    with pytest.raises(ProviderValidationError) as updating:
        await providers.update(item.id, config=legacy, expected_revision=item.revision)
    assert updating.value.error is ProviderCode.INVALID
    assert (await providers.list_providers()).items == (item,)

    async with database.transaction() as session:
        await session.execute(update(Provider).where(Provider.id == item.id).values(name=legacy.name))
    assert (await providers.get(item.id)).config == legacy
    saved = await providers.update(item.id, config=config, expected_revision=item.revision)
    assert saved.config == config and saved.revision == item.revision + 1


@pytest.mark.parametrize(
    "url",
    [
        "https://demo.example.test/v1",
        "http://localhost:11434/v1",
        "http://[::1]:8080",
    ],
)
def test_supported_urls(url: str) -> None:
    assert replace(_DRAFT, base_url=url).base_url == url


@pytest.mark.parametrize(
    "url",
    [
        "",
        "file:///tmp",
        "http:example.test",
        "https:///v1",
        "https://user:marker@example.test",
        "https://example.test?a=marker",
        "https://example.test#marker",
        "https://example.test:65536",
        "https://example.test:0",
        "https://example.test/\n",
        "https://example.test/abc def",
        "http://[::",
        "https://example.test\\marker",
        "http://:8080",
    ],
)
def test_invalid_urls_hide_input(url: str) -> None:
    with pytest.raises(ProviderValidationError) as caught:
        replace(_DRAFT, base_url=url)
    assert caught.value.error is ProviderCode.URL
    assert "marker" not in str(caught.value)


def test_invalid_configuration() -> None:
    for name in ("", " \t", "a\x00b", "a\nb"):
        with pytest.raises(ProviderValidationError) as invalid:
            replace(_DRAFT, name=name)
        assert invalid.value.error is ProviderCode.INVALID
    with pytest.raises(ProviderValidationError) as invalid:
        replace(_DRAFT, protocol="chatcompletions")
    assert invalid.value.error is ProviderCode.INVALID
    with pytest.raises(ProviderValidationError) as missing:
        replace(_DRAFT, enabled=True)
    assert missing.value.error is ProviderCode.AUTH
    with pytest.raises(ProviderValidationError) as unexpected:
        replace(_DRAFT, auth_type="none", credential_id=uuid7())
    assert unexpected.value.error is ProviderCode.AUTH


@pytest.mark.asyncio
async def test_edit_enable_detach_and_delete(providers: ProviderService, credentials: CredentialService) -> None:
    ref = await credentials.create(kind="api_key", source=_ENV)
    draft = await providers.create(_DRAFT)
    assert draft.id.version == 7
    assert draft.updated_at == draft.created_at
    assert draft.config == _DRAFT and draft.config.enabled is False
    with patch.object(credentials, "resolve", side_effect=AssertionError):
        config = replace(draft.config, credential_id=ref.id, enabled=True)
        current = await providers.update(draft.id, expected_revision=draft.revision, config=config)
        assert current == await providers.get(draft.id)
        assert current.config == config
        assert current.created_at == draft.created_at
        assert current.revision == draft.revision + 1 == 2
        assert "DEMO_TOKEN" not in repr(await providers.list_providers())
    with pytest.raises(CredentialError) as blocked:
        await credentials.delete(ref.id, expected_revision=ref.revision)
    assert blocked.value.error is CredentialCode.IN_USE

    new = replace(current.config, enabled=False, credential_id=None, name="已停用")
    disabled = await providers.update(current.id, expected_revision=current.revision, config=new)
    await credentials.delete(ref.id, expected_revision=ref.revision)
    assert disabled.config == new
    await providers.delete(disabled.id, expected_revision=disabled.revision)
    with pytest.raises(ProviderError) as missing:
        await providers.get(disabled.id)
    assert missing.value.error is ProviderCode.NOT_FOUND


@pytest.mark.asyncio
async def test_anonymous_and_pagination(providers: ProviderService) -> None:
    empty = await providers.list_providers()
    assert not empty.items
    assert empty.next_after_id is None
    config = replace(_DRAFT, auth_type="none", enabled=True)
    # 插入顺序故意不同于 ID 顺序，避免无排序的查询碰巧通过。
    ids = [uuid7() for _ in range(3)]
    with patch("app.model_provider.provider_service.uuid7", side_effect=[ids[2], ids[0], ids[1]]):
        rows = [await providers.create(config) for _ in range(3)]
    rows.sort(key=lambda row: row.id)
    first = await providers.list_providers(limit=2)
    assert first.items == tuple(rows[:2])
    assert first.next_after_id == rows[1].id
    await providers.delete(rows[1].id, expected_revision=rows[1].revision)
    last = await providers.list_providers(after_id=first.next_after_id, limit=1)
    assert last.items == (rows[2],)
    assert last.next_after_id is None
    for invalid in (0, -1, True, 201):
        with pytest.raises(ProviderValidationError):
            await providers.list_providers(limit=invalid)


@pytest.mark.asyncio
async def test_next_page_invalid_protocol_does_not_block_current_page(
    database: Database, providers: ProviderService
) -> None:
    first, second = sorted([await providers.create(_DRAFT) for _ in range(2)], key=lambda row: row.id)
    # 第二条仅用于判断是否还有下一页，翻页后才应校验它的协议。
    async with database.transaction() as session:
        await session.execute(update(Provider).where(Provider.id == second.id).values(protocol="unsupported-marker"))

    page = await providers.list_providers(limit=1)
    assert page.items == (first,)
    assert page.next_after_id == first.id

    with pytest.raises(DatabaseOperationError) as failed:
        await providers.list_providers(after_id=page.next_after_id, limit=1)
    assert failed.value.error is DatabaseCode.OPERATION_FAILED
    assert isinstance(failed.value.__cause__, ProviderValidationError)


@pytest.mark.asyncio
async def test_invalid_credential_does_not_write(providers: ProviderService, credentials: CredentialService) -> None:
    wrong = await credentials.create(kind="password", source=_ENV)
    for uid, code in [(wrong.id, ProviderCode.CREDENTIAL_KIND_MISMATCH), (uuid7(), ProviderCode.CREDENTIAL_NOT_FOUND)]:
        with pytest.raises(ProviderError) as failed:
            await providers.create(replace(_DRAFT, credential_id=uid))
        assert failed.value.error is code
        if code is ProviderCode.CREDENTIAL_NOT_FOUND:
            assert isinstance(failed.value.__cause__, CredentialError)
            assert failed.value.__cause__.error is CredentialCode.NOT_FOUND
    assert not (await providers.list_providers()).items


@pytest.mark.asyncio
async def test_unique_and_rollback(providers: ProviderService, credentials: CredentialService) -> None:
    ref = await credentials.create(kind="api_key", source=SecretStr("private-test-marker"))
    config = replace(_DRAFT, credential_id=ref.id)
    first = await providers.create(config)
    old = await credentials.create(kind="api_key", source=_ENV)
    second = await providers.create(replace(_DRAFT, credential_id=old.id, enabled=True))
    with pytest.raises(ProviderError) as occupied:
        await providers.update(second.id, expected_revision=second.revision, config=config)
    assert occupied.value.error is ProviderCode.CREDENTIAL_IN_USE
    assert await providers.get(second.id) == second
    with pytest.raises(CredentialError) as blocked:
        await credentials.delete(old.id, expected_revision=old.revision)
    assert blocked.value.error is CredentialCode.IN_USE
    assert "private-test-marker" not in repr(await providers.list_providers())
    await providers.delete(first.id, expected_revision=first.revision)
    assert await credentials.get_info(ref.id) == ref
    rebound = await providers.update(second.id, expected_revision=second.revision, config=config)
    assert rebound.config == config
    await credentials.delete(old.id, expected_revision=old.revision)
    assert await providers.get(second.id) == rebound


@pytest.mark.asyncio
async def test_invalid_replacement_preserves_active_provider(
    providers: ProviderService, credentials: CredentialService
) -> None:
    old = await credentials.create(kind="api_key", source=_ENV)
    wrong = await credentials.create(kind="password", source=_ENV)
    current = await providers.create(replace(_DRAFT, enabled=True, credential_id=old.id))
    for uid, code in [(wrong.id, ProviderCode.CREDENTIAL_KIND_MISMATCH), (uuid7(), ProviderCode.CREDENTIAL_NOT_FOUND)]:
        with pytest.raises(ProviderError) as err:
            await providers.update(
                current.id,
                expected_revision=current.revision,
                config=replace(current.config, name="修改失败", credential_id=uid),
            )
        assert err.value.error is code
        assert await providers.get(current.id) == current


@pytest.mark.asyncio
async def test_stale_writes_cannot_recreate_deleted_provider(providers: ProviderService) -> None:
    row = await providers.create(_DRAFT)
    await providers.delete(row.id, expected_revision=row.revision)
    with pytest.raises(ProviderError) as stale_update:
        await providers.update(row.id, expected_revision=row.revision, config=row.config)
    with pytest.raises(ProviderError) as stale_delete:
        await providers.delete(row.id, expected_revision=row.revision)
    assert stale_update.value.error is stale_delete.value.error is ProviderCode.CONFLICT
    assert not (await providers.list_providers()).items


@pytest.mark.asyncio
async def test_cancel_after_update_rolls_back(database: Database, providers: ProviderService) -> None:
    row = await providers.create(_DRAFT)
    async with database.transaction() as session:
        engine = (await session.connection()).sync_engine

    # SQL 已执行，事务尚未提交。在游标处理之外取消，验证业务事务本身会回滚。
    def cancel_after_update(_conn: Connection, statement: object, *_args: object) -> None:
        if isinstance(statement, Update):
            raise asyncio.CancelledError

    event.listen(engine, "after_execute", cancel_after_update)
    try:
        with pytest.raises(asyncio.CancelledError):
            await providers.update(row.id, expected_revision=row.revision, config=replace(row.config, name="取消"))
    finally:
        event.remove(engine, "after_execute", cancel_after_update)

    assert await providers.get(row.id) == row


@pytest.mark.asyncio
async def test_cancel_during_cursor_execution_preserves_committed_provider(
    startup_settings: DatabaseSettings, tmp_path: Path
) -> None:
    # 游标回调中取消可能使连接失效。使用能独立提交的隔离库，避免依赖同一连接上的临时表。
    def cancel_after_write(_conn: Connection, _cursor: object, sql: str, *_args: object) -> None:
        if sql.lower().strip().startswith("update model_providers"):
            raise asyncio.CancelledError

    async with open_application_database(startup_settings) as database:
        providers = ProviderService(database, _make_credentials(database, tmp_path))
        row = await providers.create(_DRAFT)
        async with database.transaction() as session:
            engine = (await session.connection()).sync_engine

        event.listen(engine, "after_cursor_execute", cancel_after_write)
        try:
            with pytest.raises(asyncio.CancelledError):
                await providers.update(row.id, expected_revision=row.revision, config=replace(row.config, name="取消"))
        finally:
            event.remove(engine, "after_cursor_execute", cancel_after_write)

        assert await providers.get(row.id) == row

    async with open_database(startup_settings) as observer:
        reopened = ProviderService(observer, _make_credentials(observer, tmp_path))
        assert await reopened.get(row.id) == row


@pytest.mark.asyncio
async def test_invalid_stored_config_is_a_storage_error(database: Database, providers: ProviderService) -> None:
    row = await providers.create(_DRAFT)
    # 模拟外部写入了数据库允许但当前业务层不支持的协议。
    async with database.transaction() as session:
        await session.execute(update(Provider).where(Provider.id == row.id).values(protocol="unsupported-marker"))
    with pytest.raises(DatabaseOperationError) as failed:
        await providers.get(row.id)
    assert failed.value.error is DatabaseCode.OPERATION_FAILED
    assert isinstance(failed.value.__cause__, ProviderValidationError)
    assert "unsupported-marker" not in str(failed.value)


@pytest.mark.asyncio
async def test_cannot_delete_provider_used_by_disabled_model(database: Database, providers: ProviderService) -> None:
    row = await providers.create(_DRAFT)
    async with database.transaction() as session:
        session.add(
            Model(
                id=uuid7(),
                provider_id=row.id,
                remote_model_id="demo",
                display_name="demo",
                enabled=False,
                created_at=row.created_at,
                updated_at=row.updated_at,
            )
        )
    with pytest.raises(ProviderError) as blocked:
        await providers.delete(row.id, expected_revision=row.revision)
    assert blocked.value.error is ProviderCode.IN_USE
    assert await providers.get(row.id) == row


@pytest.mark.asyncio
async def test_deleted_credential_between_check_and_insert(
    providers: ProviderService, credentials: CredentialService
) -> None:
    ref = await credentials.create(kind="api_key", source=_ENV)

    async def remove_before_insert(uid: UUID) -> CredentialInfo:
        assert uid == ref.id
        await credentials.delete(uid, expected_revision=ref.revision)
        return ref

    with patch.object(credentials, "get_info", side_effect=remove_before_insert), pytest.raises(ProviderError) as err:
        await providers.create(replace(_DRAFT, credential_id=ref.id))
    assert err.value.error is ProviderCode.CONFLICT
    assert not (await providers.list_providers()).items


@pytest.mark.asyncio
async def test_unknown_constraint_propagates(providers: ProviderService) -> None:
    original = await providers.create(_DRAFT)
    with (
        patch("app.model_provider.provider_service.uuid7", return_value=original.id),
        pytest.raises(DatabaseConstraintError),
    ):
        await providers.create(_DRAFT)
    assert await providers.get(original.id) == original


@pytest.mark.asyncio
async def test_versions_and_clock_rollback(database: Database, providers: ProviderService) -> None:
    future = datetime(2099, 1, 1, tzinfo=UTC)
    async with database.transaction() as session:
        row = await ProviderRepository(session).add(uuid7(), config=_DRAFT, now=future)
    newer = await providers.update(row.id, expected_revision=row.revision, config=row.config)
    assert newer.updated_at < row.updated_at and newer.revision == row.revision + 1
    with pytest.raises(ProviderError) as err:
        await providers.delete(row.id, expected_revision=row.revision)
    assert err.value.error is ProviderCode.CONFLICT
    assert await providers.get(row.id) == newer


@pytest.mark.asyncio
async def test_concurrent_updates_and_reopen(tmp_path: Path, startup_settings: DatabaseSettings) -> None:
    settings = Settings(config_file=tmp_path / "config.toml", database=startup_settings)
    async with open_application(settings, environment={}) as app:
        ref = await app.credentials.create(kind="api_key", source=_ENV)
        row = await app.providers.create(replace(_DRAFT, credential_id=ref.id))

        async def change(name: str) -> ProviderInfo | ProviderError:
            try:
                return await app.providers.update(
                    row.id, expected_revision=row.revision, config=replace(row.config, name=name)
                )
            except ProviderError as exc:
                return exc

        results = await asyncio.gather(change("first"), change("second"))
        (winner,) = [r for r in results if isinstance(r, ProviderInfo)]
        (loser,) = [r for r in results if isinstance(r, ProviderError)]
        assert loser.error is ProviderCode.CONFLICT
        assert winner.config.credential_id == ref.id
    with pytest.raises(DatabaseError) as closed:
        await app.providers.get(row.id)
    assert closed.value.error is DatabaseCode.CLOSED
    async with open_application(settings, environment={}) as reopened:
        assert await reopened.providers.get(row.id) == winner


@pytest.mark.asyncio
async def test_concurrent_credential_binding(tmp_path: Path, startup_settings: DatabaseSettings) -> None:
    settings = Settings(config_file=tmp_path / "config.toml", database=startup_settings)
    async with (
        open_application(settings, environment={}) as first,
        open_application(settings, environment={}) as second,
    ):
        ref = await first.credentials.create(kind="api_key", source=_ENV)
        config = replace(_DRAFT, credential_id=ref.id, enabled=True)

        async def bind(service: ProviderService) -> ProviderInfo | ProviderError:
            try:
                return await service.create(config)
            except ProviderError as exc:
                return exc

        results = await asyncio.gather(bind(first.providers), bind(second.providers))
        (winner,) = [r for r in results if isinstance(r, ProviderInfo)]
        (loser,) = [r for r in results if isinstance(r, ProviderError)]
        assert loser.error is ProviderCode.CREDENTIAL_IN_USE
        assert (await first.providers.list_providers()).items == (winner,)
        assert await second.providers.get(winner.id) == winner


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "version", [True, False, 0, -1, 1.0, "1", None, 2**63, datetime.now(), datetime.max.replace(tzinfo=UTC)]
)
async def test_reject_provider_revision_before_io(providers: ProviderService, version: int) -> None:
    with patch.object(Database, "transaction") as transaction:
        with pytest.raises(ProviderValidationError) as edit:
            await providers.update(uuid7(), expected_revision=version, config=_DRAFT)
        with pytest.raises(ProviderValidationError) as delete:
            await providers.delete(uuid7(), expected_revision=version)
        transaction.assert_not_called()
    assert edit.value.error is delete.value.error is ProviderCode.INVALID


@pytest.mark.asyncio
async def test_last_provider_revision(database: Database, providers: ProviderService) -> None:
    current = await providers.create(_DRAFT)
    maximum = 2**63 - 1
    async with database.transaction() as session:
        await session.execute(update(Provider).where(Provider.id == current.id).values(revision=maximum - 1))

    last = await providers.update(current.id, expected_revision=maximum - 1, config=_DRAFT)
    assert last.revision == maximum
    with pytest.raises(ProviderError) as blocked:
        await providers.update(current.id, expected_revision=maximum, config=_DRAFT)
    assert blocked.value.error is ProviderCode.CONFLICT
    async with database.transaction() as session:
        assert (
            await ProviderRepository(session).update(
                current.id, config=_DRAFT, expected_revision=maximum, now=datetime.now(UTC)
            )
            is None
        )
    assert await providers.get(current.id) == last
    await providers.delete(current.id, expected_revision=maximum)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "timestamp",
    ["invalid", b"invalid", "0001-01-01 00:00:00+01:00"],
    ids=["syntax", "blob", "utc-underflow"],
)
async def test_next_page_decode_failure_does_not_hide_valid_provider(tmp_path: Path, timestamp: str | bytes) -> None:
    async with open_database(DatabaseSettings(data_dir=tmp_path)) as db:
        async with db.transaction() as session:
            connection = await session.connection()
            await connection.run_sync(load_model_metadata().create_all)
        async with db.transaction() as session:
            repo = ProviderRepository(session)
            first = await repo.add(uuid7(), config=_DRAFT, now=datetime.now(UTC))
            second = await repo.add(uuid7(), config=_DRAFT, now=datetime.now(UTC))
            await session.execute(
                text("UPDATE model_providers SET created_at = :timestamp WHERE id = :id"),
                {"timestamp": timestamp, "id": second.id.hex},
            )
        async with db.transaction() as session:
            page = await ProviderRepository(session).list_after(after_id=None, limit=1)
            assert page.items == (first,) and page.next_after_id == first.id

        with pytest.raises(DatabaseOperationError) as failed:
            async with db.transaction() as session:
                await ProviderRepository(session).list_after(after_id=first.id, limit=1)
        assert failed.value.error is DatabaseCode.OPERATION_FAILED
