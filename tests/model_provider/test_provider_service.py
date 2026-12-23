"""验证供应商管理的配置、关联、分页、并发写入和应用生命周期。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid7

import pytest
from pydantic import SecretStr
from sqlalchemy import update

from app.bootstrap.build import open_application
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
from app.model_provider.persistence.repository import ProviderRepository
from app.model_provider.service import ProviderService
from app.model_provider.types import ProviderInfo, ProviderInput
from app.storage.codes import DatabaseCode
from app.storage.database import Database
from app.storage.errors import DatabaseConstraintError, DatabaseError, DatabaseOperationError
from tests.credentials.memory_keyring import MemoryKeyring

_DRAFT = ProviderInput(name="测试连接", base_url="https://gateway.example.test/v1")
_ENV = EnvReference("DEMO_TOKEN")


@pytest.fixture
def credentials(database: Database, tmp_path: Path) -> CredentialService:
    backend = MemoryKeyring()
    store = SystemKeyStore(tmp_path, backend_factory=lambda: backend)
    return CredentialService(database, CredentialCipher(store), environment={})


@pytest.fixture
def providers(database: Database, credentials: CredentialService) -> ProviderService:
    return ProviderService(database, credentials)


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
        current = await providers.update(draft.id, expected_updated_at=draft.updated_at, config=config)
        assert current == await providers.get(draft.id)
        assert current.config == config
        assert current.created_at == draft.created_at < current.updated_at
        assert "DEMO_TOKEN" not in repr(await providers.list_providers())
    with pytest.raises(CredentialError) as blocked:
        await credentials.delete(ref.id, expected_updated_at=ref.updated_at)
    assert blocked.value.error is CredentialCode.IN_USE

    new = replace(current.config, enabled=False, credential_id=None, name="已停用")
    local = current.updated_at.astimezone(timezone(timedelta(hours=8)))
    disabled = await providers.update(current.id, expected_updated_at=local, config=new)
    await credentials.delete(ref.id, expected_updated_at=ref.updated_at)
    assert disabled.config == new
    await providers.delete(disabled.id, expected_updated_at=disabled.updated_at)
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
    with patch("app.model_provider.service.uuid7", side_effect=[ids[2], ids[0], ids[1]]):
        rows = [await providers.create(config) for _ in range(3)]
    rows.sort(key=lambda row: row.id)
    first = await providers.list_providers(limit=2)
    assert first.items == tuple(rows[:2])
    assert first.next_after_id == rows[1].id
    await providers.delete(rows[1].id, expected_updated_at=rows[1].updated_at)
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
    for uid, code in [(wrong.id, CredentialCode.KIND_MISMATCH), (uuid7(), CredentialCode.NOT_FOUND)]:
        with pytest.raises(CredentialError) as failed:
            await providers.create(replace(_DRAFT, credential_id=uid))
        assert failed.value.error is code
    assert not (await providers.list_providers()).items


@pytest.mark.asyncio
async def test_unique_and_rollback(providers: ProviderService, credentials: CredentialService) -> None:
    ref = await credentials.create(kind="api_key", source=SecretStr("private-test-marker"))
    config = replace(_DRAFT, credential_id=ref.id)
    first = await providers.create(config)
    old = await credentials.create(kind="api_key", source=_ENV)
    second = await providers.create(replace(_DRAFT, credential_id=old.id, enabled=True))
    with pytest.raises(ProviderError) as occupied:
        await providers.update(second.id, expected_updated_at=second.updated_at, config=config)
    assert occupied.value.error is ProviderCode.CREDENTIAL_IN_USE
    assert await providers.get(second.id) == second
    with pytest.raises(CredentialError) as blocked:
        await credentials.delete(old.id, expected_updated_at=old.updated_at)
    assert blocked.value.error is CredentialCode.IN_USE
    assert "private-test-marker" not in repr(await providers.list_providers())
    await providers.delete(first.id, expected_updated_at=first.updated_at)
    assert await credentials.get_info(ref.id) == ref
    rebound = await providers.update(second.id, expected_updated_at=second.updated_at, config=config)
    assert rebound.config == config
    await credentials.delete(old.id, expected_updated_at=old.updated_at)
    assert await providers.get(second.id) == rebound


@pytest.mark.asyncio
async def test_invalid_replacement_preserves_active_provider(
    providers: ProviderService, credentials: CredentialService
) -> None:
    old = await credentials.create(kind="api_key", source=_ENV)
    wrong = await credentials.create(kind="password", source=_ENV)
    current = await providers.create(replace(_DRAFT, enabled=True, credential_id=old.id))
    for uid, code in [(wrong.id, CredentialCode.KIND_MISMATCH), (uuid7(), CredentialCode.NOT_FOUND)]:
        with pytest.raises(CredentialError) as err:
            await providers.update(
                current.id,
                expected_updated_at=current.updated_at,
                config=replace(current.config, name="修改失败", credential_id=uid),
            )
        assert err.value.error is code
        assert await providers.get(current.id) == current


@pytest.mark.asyncio
async def test_stale_writes_cannot_recreate_deleted_provider(providers: ProviderService) -> None:
    row = await providers.create(_DRAFT)
    await providers.delete(row.id, expected_updated_at=row.updated_at)
    with pytest.raises(ProviderError) as stale_update:
        await providers.update(row.id, expected_updated_at=row.updated_at, config=row.config)
    with pytest.raises(ProviderError) as stale_delete:
        await providers.delete(row.id, expected_updated_at=row.updated_at)
    assert stale_update.value.error is stale_delete.value.error is ProviderCode.CONFLICT
    assert not (await providers.list_providers()).items


@pytest.mark.asyncio
async def test_cancel_after_update_rolls_back(providers: ProviderService) -> None:
    row = await providers.create(_DRAFT)
    original = ProviderRepository.update

    async def cancel_before_commit(
        repo: ProviderRepository, uid: UUID, config: ProviderInput, expected: datetime, updated_at: datetime
    ) -> None:
        changed = await original(repo, uid, config, expected, updated_at)
        assert changed is not None and changed.config == config
        raise asyncio.CancelledError

    with patch.object(ProviderRepository, "update", cancel_before_commit), pytest.raises(asyncio.CancelledError):
        await providers.update(row.id, expected_updated_at=row.updated_at, config=replace(row.config, name="取消"))
    assert await providers.get(row.id) == row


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
        await providers.delete(row.id, expected_updated_at=row.updated_at)
    assert blocked.value.error is ProviderCode.IN_USE
    assert await providers.get(row.id) == row


@pytest.mark.asyncio
async def test_deleted_credential_between_check_and_insert(
    providers: ProviderService, credentials: CredentialService
) -> None:
    ref = await credentials.create(kind="api_key", source=_ENV)

    async def remove_before_insert(uid: UUID) -> CredentialInfo:
        assert uid == ref.id
        await credentials.delete(uid, expected_updated_at=ref.updated_at)
        return ref

    with patch.object(credentials, "get_info", side_effect=remove_before_insert), pytest.raises(ProviderError) as err:
        await providers.create(replace(_DRAFT, credential_id=ref.id))
    assert err.value.error is ProviderCode.CONFLICT
    assert not (await providers.list_providers()).items


@pytest.mark.asyncio
async def test_unknown_constraint_propagates(providers: ProviderService) -> None:
    original = await providers.create(_DRAFT)
    with patch("app.model_provider.service.uuid7", return_value=original.id), pytest.raises(DatabaseConstraintError):
        await providers.create(_DRAFT)
    assert await providers.get(original.id) == original


@pytest.mark.asyncio
async def test_versions_and_clock_rollback(database: Database, providers: ProviderService) -> None:
    future = datetime(2099, 1, 1, tzinfo=UTC)
    async with database.transaction() as session:
        row = await ProviderRepository(session).add(uuid7(), _DRAFT, future)
    newer = await providers.update(row.id, expected_updated_at=row.updated_at, config=row.config)
    assert newer.updated_at == row.updated_at + timedelta(microseconds=1)
    with pytest.raises(ProviderError) as err:
        await providers.delete(row.id, expected_updated_at=row.updated_at)
    assert err.value.error is ProviderCode.CONFLICT
    for version in (datetime.now(), datetime.max.replace(tzinfo=UTC)):
        with pytest.raises(ProviderValidationError):
            await providers.update(row.id, expected_updated_at=version, config=row.config)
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
                    row.id, expected_updated_at=row.updated_at, config=replace(row.config, name=name)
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
