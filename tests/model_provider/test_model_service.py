"""验证模型配置、JSON 语义、关联、分页、并发更新及应用装配。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import create_autospec, patch
from uuid import UUID, uuid7

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update

from app.bootstrap.build import open_application
from app.bootstrap.model_registry import load_model_metadata
from app.config.database import DatabaseSettings
from app.config.settings import Settings
from app.credentials.service import CredentialService
from app.credentials.types import EnvReference
from app.model_provider.capabilities import ModelCapabilities
from app.model_provider.codes import ModelCode, ProviderCode
from app.model_provider.compatibility import ParameterIssue
from app.model_provider.errors import ModelError, ModelValidationError, ProviderError
from app.model_provider.model_service import ModelService
from app.model_provider.model_types import ModelInfo, ModelInput, ModelPage
from app.model_provider.parameters import ModelParameters
from app.model_provider.persistence.model_repository import ModelRepository
from app.model_provider.persistence.models import Model
from app.model_provider.persistence.repository import ProviderRepository
from app.model_provider.types import ProviderInput
from app.storage.codes import DatabaseCode
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseConstraintError, DatabaseError, DatabaseOperationError

_PROVIDER = ProviderInput(name="测试连接", base_url="https://example.test/v1", auth_type="none", enabled=True)


def _input(provider_id: UUID, remote: str = "chat-v1") -> ModelInput:
    return ModelInput(provider_id=provider_id, remote_model_id=remote, display_name="对话", enabled=True)


@pytest.fixture
def models(database: Database) -> ModelService:
    return ModelService(database, create_autospec(CredentialService, instance=True, spec_set=True))


async def _provider(database: Database) -> UUID:
    async with database.transaction() as session:
        info = await ProviderRepository(session).add(uuid7(), _PROVIDER, datetime.now(UTC))
        return info.id


@pytest_asyncio.fixture
async def provider_id(database: Database) -> UUID:
    return await _provider(database)


@pytest.mark.parametrize("count", [0, -1, True, 2**31])
def test_token_limits(count: int) -> None:
    config = _input(uuid7())
    with pytest.raises(ModelValidationError):
        replace(config, context_window=count)
    with pytest.raises(ModelValidationError):
        replace(config, max_output_tokens=count)


def test_token_limits_are_inclusive() -> None:
    config = replace(_input(uuid7()), context_window=2**31 - 1, max_output_tokens=1)
    assert (config.context_window, config.max_output_tokens) == (2**31 - 1, 1)


@pytest.mark.parametrize("value", ["", "  ", "a\nb", "a\x00b"])
def test_invalid_names(value: str) -> None:
    config = _input(uuid7())
    with pytest.raises(ModelValidationError):
        replace(config, display_name=value)
    with pytest.raises(ModelValidationError):
        replace(config, remote_model_id=value)


def test_remote_id_not_silently_trimmed() -> None:
    for remote in (" chat", "chat "):
        with pytest.raises(ModelValidationError) as invalid:
            _input(uuid7(), remote)
        assert invalid.value.error is ModelCode.INVALID


def test_known_conflicts_only() -> None:
    params = ModelParameters(version=1, temperature=0, max_tokens=512, stop=("end",))
    config = replace(_input(uuid7()), default_parameters=params, max_output_tokens=512)
    assert config.parameter_issues() == (ParameterIssue("temperature", "unknown"), ParameterIssue("stop", "unknown"))
    with pytest.raises(ModelValidationError) as invalid:
        replace(config, max_output_tokens=511, capabilities=ModelCapabilities(version=1, supports_stop=False))
    assert invalid.value.error is ModelCode.PARAMETERS
    assert invalid.value.issues == (
        ParameterIssue("max_tokens", "above_max", 511),
        ParameterIssue("stop", "unsupported"),
    )


@pytest.mark.asyncio
async def test_round_trip_and_clear(database: Database, models: ModelService, provider_id: UUID) -> None:
    plain = _input(provider_id)
    config = replace(
        plain,
        context_window=4096,
        max_output_tokens=512,
        capabilities=ModelCapabilities(version=1, input_modalities=("text",), streaming=False),
        default_parameters=ModelParameters(version=1, temperature=0.0, top_p=None, seed=0, stop=()),
    )
    model = await models.create(config)
    assert model.id.version == 7
    assert model.created_at == model.updated_at
    assert model.config == config
    assert await models.get(model.id) == model
    off = await models.set_enabled(model.id, expected_updated_at=model.updated_at, enabled=False)
    assert off.config == replace(config, enabled=False)
    assert off.updated_at > model.updated_at
    stored = await models.get(model.id)
    assert stored == off
    params = stored.config.default_parameters
    assert params is not None
    # 两个参数对象的值相同，也可能有不同的显式字段。用真实的覆盖行为验证。
    defaults = ModelParameters(version=1, temperature=1.0, top_p=0.8, top_k=20, seed=5, stop=("end",))
    assert defaults.with_overrides(params) == ModelParameters(
        version=1, temperature=0.0, top_p=None, top_k=20, seed=0, stop=()
    )

    async with database.transaction() as session:
        row = await session.get(Model, model.id)
        assert row is not None
        assert row.capabilities == {"version": 1, "input_modalities": ["text"], "streaming": False}
        assert row.default_parameters == {"version": 1, "temperature": 0.0, "top_p": None, "seed": 0, "stop": []}

    updated = await models.update(model.id, expected_updated_at=off.updated_at, config=plain)
    assert updated == await models.get(model.id)
    assert updated.config == plain
    assert updated.created_at == model.created_at
    assert updated.updated_at > off.updated_at
    async with database.transaction() as session:
        cleared = select(Model.id).where(
            Model.id == model.id, Model.capabilities.is_(None), Model.default_parameters.is_(None)
        )
        assert await session.scalar(cleared) == model.id


@pytest.mark.asyncio
async def test_constraints_and_move(database: Database, models: ModelService, provider_id: UUID) -> None:
    other = await _provider(database)
    first = await models.create(_input(provider_id))
    second = await models.create(_input(other))
    for config, expected in ((first.config, ModelCode.DUPLICATE), (_input(uuid7()), ModelCode.PROVIDER_NOT_FOUND)):
        with pytest.raises(ModelError) as failure:
            await models.create(config)
        assert failure.value.error is expected
        with pytest.raises(ModelError) as failure:
            await models.update(second.id, expected_updated_at=second.updated_at, config=config)
        assert failure.value.error is expected
        assert await models.get(second.id) == second

    moved = await models.update(second.id, expected_updated_at=second.updated_at, config=_input(provider_id, "chat-v2"))
    assert moved.config == _input(provider_id, "chat-v2")
    assert moved.id == second.id
    assert await models.get(second.id) == moved
    assert await models.list_models(provider_id=other) == ModelPage((), None)


@pytest.mark.asyncio
async def test_primary_key_collision_is_not_duplicate_remote_id(models: ModelService, provider_id: UUID) -> None:
    original = await models.create(_input(provider_id))
    with (
        patch("app.model_provider.model_service.uuid7", return_value=original.id),
        pytest.raises(DatabaseConstraintError),
    ):
        await models.create(_input(provider_id, "another"))
    assert await models.get(original.id) == original


@pytest.mark.asyncio
async def test_filtered_pages(database: Database, models: ModelService, provider_id: UUID) -> None:
    other = await _provider(database)
    assert await models.list_models() == ModelPage((), None)
    disabled = await models.create(replace(_input(provider_id, "a"), enabled=False))
    first = await models.create(_input(provider_id, "b"))
    extra = await models.create(_input(other))
    last = await models.create(_input(provider_id, "c"))
    hidden = await models.create(replace(_input(provider_id, "d"), enabled=False))
    assert await models.list_models(limit=200) == ModelPage((disabled, first, extra, last, hidden), None)
    assert await models.list_models(provider_id=provider_id) == ModelPage((disabled, first, last, hidden), None)
    assert await models.list_models(selectable_only=True) == ModelPage((first, extra, last), None)
    assert await models.list_models(provider_id=provider_id, selectable_only=True, limit=2) == ModelPage(
        (first, last), None
    )
    page = await models.list_models(provider_id=provider_id, selectable_only=True, limit=1)
    assert page == ModelPage((first,), first.id)
    await models.delete(first.id, expected_updated_at=first.updated_at)
    page = await models.list_models(provider_id=provider_id, selectable_only=True, limit=1, after_id=page.next_after_id)
    assert page == ModelPage((last,), None)
    assert await models.list_models(selectable_only=True, after_id=last.id) == ModelPage((), None)


@pytest.mark.asyncio
async def test_default_and_maximum_page_sizes(database: Database, models: ModelService, provider_id: UUID) -> None:
    ids = [uuid7() for _ in range(201)]
    now = datetime.now(UTC)
    # 逆序写入，确保翻页依赖模型 ID 排序。
    async with database.transaction() as session:
        session.add_all(
            Model(
                id=uid,
                provider_id=provider_id,
                remote_model_id=uid.hex,
                display_name="测试模型",
                enabled=True,
                created_at=now,
                updated_at=now,
            )
            for uid in reversed(ids)
        )

    default = await models.list_models()
    assert [item.id for item in default.items] == ids[:100]
    assert default.next_after_id == ids[99]
    full = await models.list_models(limit=200)
    assert [item.id for item in full.items] == ids[:200]
    assert full.next_after_id == ids[199]
    last = await models.list_models(limit=200, after_id=full.next_after_id)
    assert [item.id for item in last.items] == ids[200:]
    assert last.next_after_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [True, 0, -1, 201])
async def test_bad_page_size(models: ModelService, limit: int) -> None:
    with pytest.raises(ModelValidationError) as invalid:
        await models.list_models(limit=limit)
    assert invalid.value.error is ModelCode.INVALID


@pytest.mark.asyncio
async def test_validate_only_current_page(database: Database, models: ModelService, provider_id: UUID) -> None:
    ok = await models.create(_input(provider_id))
    bad = await models.create(_input(provider_id, "bad"))
    async with database.transaction() as session:
        await session.execute(update(Model).where(Model.id == bad.id).values(capabilities={"version": 99}))

    assert await models.list_models(limit=1) == ModelPage((ok,), ok.id)
    with pytest.raises(DatabaseOperationError) as invalid:
        await models.list_models(limit=1, after_id=ok.id)
    assert invalid.value.error is DatabaseCode.OPERATION_FAILED
    with pytest.raises(DatabaseOperationError):
        await models.get(bad.id)


@pytest.mark.asyncio
async def test_stored_parameter_conflict_rolls_back_toggle(
    database: Database, models: ModelService, provider_id: UUID
) -> None:
    model = await models.create(replace(_input(provider_id), max_output_tokens=32))
    # 两个字段各自合法，组合后才违反模型的输出上限。
    async with database.transaction() as session:
        await session.execute(
            update(Model).where(Model.id == model.id).values(default_parameters={"version": 1, "max_tokens": 64})
        )
    with pytest.raises(DatabaseOperationError) as failure:
        await models.set_enabled(model.id, expected_updated_at=model.updated_at, enabled=False)
    assert failure.value.error is DatabaseCode.OPERATION_FAILED
    assert isinstance(failure.value.__cause__, ModelValidationError)
    assert failure.value.__cause__.issues == (ParameterIssue("max_tokens", "above_max", 32),)
    async with database.transaction() as session:
        row = await session.get(Model, model.id)
        assert row is not None and row.enabled and row.updated_at == model.updated_at
    repaired = await models.update(model.id, expected_updated_at=model.updated_at, config=model.config)
    assert repaired.config == model.config
    assert await models.get(model.id) == repaired


@pytest.mark.asyncio
async def test_sqlite_malformed_json_on_next_page(tmp_path: Path) -> None:
    async with open_database(DatabaseSettings(data_dir=tmp_path)) as database:
        async with database.transaction() as session:
            connection = await session.connection()
            await connection.run_sync(load_model_metadata().create_all)
        models = ModelService(database, create_autospec(CredentialService, instance=True, spec_set=True))
        provider_id = await _provider(database)
        first = await models.create(_input(provider_id))
        bad = await models.create(_input(provider_id, "bad"))
        async with database.transaction() as session:
            await session.execute(text("UPDATE models SET default_parameters = '{' WHERE id = :id"), {"id": bad.id.hex})
        assert await models.list_models(limit=1) == ModelPage((first,), first.id)
        with pytest.raises(DatabaseOperationError):
            await models.list_models(limit=1, after_id=first.id)
        with pytest.raises(DatabaseOperationError):
            await models.set_enabled(bad.id, expected_updated_at=bad.updated_at, enabled=False)
        await models.delete(bad.id, expected_updated_at=bad.updated_at)


@pytest.mark.asyncio
async def test_stale_version_and_clock_rollback(database: Database, models: ModelService, provider_id: UUID) -> None:
    future = datetime(2099, 1, 1, tzinfo=UTC)
    async with database.transaction() as session:
        model = await ModelRepository(session).add(uuid7(), _input(provider_id), future)
    with pytest.raises(ModelValidationError):
        await models.delete(model.id, expected_updated_at=future.replace(tzinfo=None))
    for invalid in (datetime.max.replace(tzinfo=UTC), datetime.min.replace(tzinfo=timezone(timedelta(hours=8)))):
        with pytest.raises(ModelValidationError) as failure:
            await models.update(model.id, expected_updated_at=invalid, config=model.config)
        assert failure.value.error is ModelCode.INVALID
    local = future.astimezone(timezone(timedelta(hours=8)))
    off = await models.set_enabled(model.id, expected_updated_at=local, enabled=False)
    assert off.updated_at == future + timedelta(microseconds=1)
    with pytest.raises(ModelError) as stale_update:
        await models.update(model.id, expected_updated_at=future, config=model.config)
    with pytest.raises(ModelError) as stale_delete:
        await models.delete(model.id, expected_updated_at=future)
    assert stale_update.value.error is stale_delete.value.error is ModelCode.CONFLICT
    assert await models.get(model.id) == off
    await models.delete(model.id, expected_updated_at=off.updated_at)
    with pytest.raises(ModelError) as missing:
        await models.get(model.id)
    assert missing.value.error is ModelCode.NOT_FOUND
    with pytest.raises(ModelError) as stale:
        await models.set_enabled(model.id, expected_updated_at=off.updated_at, enabled=True)
    assert stale.value.error is ModelCode.CONFLICT


@pytest.mark.asyncio
async def test_model_management_never_resolves_credentials(tmp_path: Path, startup_settings: DatabaseSettings) -> None:
    settings = Settings(config_file=tmp_path / "config.toml", database=startup_settings)
    async with open_application(settings, environment={}) as app:
        ref = await app.credentials.create(kind="api_key", source=EnvReference("TEST_UNSET_TOKEN"))
        provider = await app.providers.create(replace(_PROVIDER, auth_type="api_key", credential_id=ref.id))

        # 即使部署环境尚未提供密钥，也应能管理和筛选模型。
        with patch.object(app.credentials, "resolve", wraps=app.credentials.resolve) as read:
            model = await app.models.create(_input(provider.id))
            assert await app.models.get(model.id) == model
            assert await app.models.list_models(selectable_only=True) == ModelPage((model,), None)
            off = await app.models.set_enabled(model.id, expected_updated_at=model.updated_at, enabled=False)
            updated = await app.models.update(model.id, expected_updated_at=off.updated_at, config=model.config)
            await app.models.delete(model.id, expected_updated_at=updated.updated_at)
            read.assert_not_called()


@pytest.mark.asyncio
async def test_provider_state_controls_selection_only(tmp_path: Path, startup_settings: DatabaseSettings) -> None:
    settings = Settings(config_file=tmp_path / "config.toml", database=startup_settings)
    async with open_application(settings, environment={}) as app:
        provider = await app.providers.create(_PROVIDER)
        model = await app.models.create(_input(provider.id))
        off = await app.providers.update(
            provider.id, expected_updated_at=provider.updated_at, config=replace(_PROVIDER, enabled=False)
        )
        disabled = await app.models.create(replace(_input(provider.id, "local"), enabled=False))
        assert (await app.models.list_models(selectable_only=True)).items == ()
        assert await app.models.get(model.id) == model
        assert (await app.models.list_models()).items == (model, disabled)
        with pytest.raises(ProviderError) as occupied:
            await app.providers.delete(provider.id, expected_updated_at=off.updated_at)
        assert occupied.value.error is ProviderCode.IN_USE

        other = await app.providers.create(replace(_PROVIDER, name="另一连接"))
        visible = await app.models.create(_input(other.id))
        assert await app.models.list_models(selectable_only=True, limit=1) == ModelPage((visible,), None)
        await app.providers.update(provider.id, expected_updated_at=off.updated_at, config=_PROVIDER)
        assert (await app.models.list_models(selectable_only=True)).items == (model, visible)
        assert await app.models.get(disabled.id) == disabled


@pytest.mark.asyncio
async def test_concurrent_writes_and_reopen(tmp_path: Path, startup_settings: DatabaseSettings) -> None:
    settings = Settings(config_file=tmp_path / "config.toml", database=startup_settings)
    # SQLite 每个引擎只有一个连接，用不同引擎验证写入竞争。
    async with (
        open_application(settings, environment={}) as app,
        open_application(settings, environment={}) as other,
    ):
        provider = await app.providers.create(_PROVIDER)
        model = await app.models.create(_input(provider.id))
        results = await asyncio.gather(
            app.models.set_enabled(model.id, expected_updated_at=model.updated_at, enabled=False),
            other.models.update(
                model.id, expected_updated_at=model.updated_at, config=replace(model.config, display_name="新名称")
            ),
            return_exceptions=True,
        )
        winners = [item for item in results if isinstance(item, ModelInfo)]
        failures = [item for item in results if isinstance(item, ModelError)]
        assert len(winners) == len(failures) == 1
        assert failures[0].error is ModelCode.CONFLICT
        assert winners[0].config in (replace(model.config, enabled=False), replace(model.config, display_name="新名称"))
        assert winners[0].updated_at > model.updated_at

    with pytest.raises(DatabaseError) as closed:
        await app.models.get(model.id)
    assert closed.value.error is DatabaseCode.CLOSED
    async with open_application(settings, environment={}) as reopened:
        assert await reopened.models.get(model.id) == winners[0]


@pytest.mark.asyncio
async def test_concurrent_duplicate_model(tmp_path: Path, startup_settings: DatabaseSettings) -> None:
    settings = Settings(config_file=tmp_path / "config.toml", database=startup_settings)
    async with (
        open_application(settings, environment={}) as first,
        open_application(settings, environment={}) as second,
    ):
        provider = await first.providers.create(_PROVIDER)
        config = _input(provider.id)
        results = await asyncio.gather(
            first.models.create(config), second.models.create(config), return_exceptions=True
        )
        (winner,) = [item for item in results if isinstance(item, ModelInfo)]
        (failure,) = [item for item in results if isinstance(item, ModelError)]
        assert failure.error is ModelCode.DUPLICATE
        assert await first.models.list_models() == ModelPage((winner,), None)
        assert await second.models.get(winner.id) == winner
