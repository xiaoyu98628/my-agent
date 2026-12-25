"""验证单次模型调用的配置、参数覆盖、凭据边界和等待密钥时的并发变更。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid7

import pytest
import pytest_asyncio
from pydantic import SecretStr
from sqlalchemy import update

from app.bootstrap.application import Application
from app.bootstrap.build import open_application
from app.config.database import DatabaseSettings
from app.config.settings import Settings
from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialError
from app.credentials.key_store import MasterKey, SystemKeyStore
from app.credentials.types import CredentialInfo, EnvReference
from app.model_provider.capabilities import ModelCapabilities
from app.model_provider.codes import ModelCode
from app.model_provider.compatibility import ParameterIssue
from app.model_provider.errors import ModelError, ModelValidationError
from app.model_provider.model_types import AuthorizedRuntime, ModelInfo, ModelInput
from app.model_provider.parameters import ModelParameters, ReasoningParameters
from app.model_provider.persistence.models import Model, Provider
from app.model_provider.provider_types import ProviderInfo, ProviderInput
from app.storage.codes import DatabaseCode
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseOperationError
from tests.credentials.memory_keyring import MemoryKeyring

pytestmark = pytest.mark.asyncio
_ANONYMOUS = ProviderInput(name="本地", base_url="https://example.test/v1", auth_type="none", enabled=True)
_ENV = EnvReference("TEST_MODEL_TOKEN")
_SECRET = SecretStr("temporary-test-value")


def _model(provider_id: UUID) -> ModelInput:
    return ModelInput(provider_id=provider_id, remote_model_id="chat-v1", display_name="对话", enabled=True)


def _authenticated(credential_id: UUID) -> ProviderInput:
    return replace(_ANONYMOUS, auth_type="api_key", credential_id=credential_id)


@pytest.fixture
def store(tmp_path: Path) -> SystemKeyStore:
    backend = MemoryKeyring()
    return SystemKeyStore(tmp_path, backend_factory=lambda: backend)


@pytest_asyncio.fixture
async def app(tmp_path: Path, startup_settings: DatabaseSettings, store: SystemKeyStore) -> AsyncIterator[Application]:
    db = startup_settings
    if db.postgresql is not None:
        single = db.postgresql.model_copy(update={"pool_size": 1, "max_overflow": 0})
        db = db.model_copy(update={"postgresql": single})
    settings = Settings(config_file=tmp_path / "config.toml", database=db)
    env = {_ENV.env_name: _SECRET.get_secret_value()}
    with patch("app.bootstrap.build.SystemKeyStore", return_value=store):
        async with open_application(settings, environment=env) as application:
            yield application


async def test_missing_model_does_not_read_credentials(app: Application) -> None:
    with patch.object(app.credentials, "resolve") as read, pytest.raises(ModelError) as missing:
        await app.models.prepare(uuid7())
    assert missing.value.error is ModelCode.NOT_FOUND
    read.assert_not_called()


async def test_anonymous_and_overrides_without_defaults(app: Application) -> None:
    provider = await app.providers.create(_ANONYMOUS)
    model = await app.models.create(_model(provider.id))
    with patch.object(app.credentials, "resolve") as read:
        runtime = await app.models.prepare(model.id)
        assert runtime.model == model and runtime.provider == provider
        assert runtime.parameters is None and runtime.issues == ()
        assert not hasattr(runtime, "auth") and not hasattr(runtime, "api_key")
        assert (await app.models.authorize(runtime)).auth == "anonymous"
        overrides = ModelParameters(version=1, temperature=0)
        custom = await app.models.prepare(model.id, overrides=overrides)
        assert custom.parameters == overrides
        assert custom.issues == (ParameterIssue("temperature", "unknown"),)
        read.assert_not_called()


async def test_merge_is_per_call_and_preserves_explicit_clears(app: Application) -> None:
    provider = await app.providers.create(_ANONYMOUS)
    defaults = ModelParameters(
        version=1,
        temperature=0.8,
        top_p=0.5,
        max_tokens=128,
        seed=1,
        stop=("end",),
        reasoning=ReasoningParameters(effort="low"),
    )
    config = replace(_model(provider.id), default_parameters=defaults, max_output_tokens=256)
    model = await app.models.create(config)
    overrides = ModelParameters(
        version=1, temperature=0, top_p=None, seed=0, stop=(), reasoning=ReasoningParameters(budget_tokens=64)
    )
    result = await app.models.prepare(model.id, overrides=overrides)
    assert result.parameters is not None
    assert result.parameters.model_dump(exclude_unset=True) == {
        "version": 1,
        "temperature": 0,
        "top_p": None,
        "max_tokens": 128,
        "seed": 0,
        "stop": (),
        "reasoning": {"budget_tokens": 64},
    }
    assert result.issues == (
        ParameterIssue("temperature", "unknown"),
        ParameterIssue("seed", "unknown"),
        ParameterIssue("reasoning", "unknown"),
    )
    assert result.model == model
    assert (await app.models.prepare(model.id)).parameters == defaults
    assert await app.models.get(model.id) == model


async def test_overrides_are_isolated_between_simultaneous_calls(app: Application) -> None:
    provider = await app.providers.create(_ANONYMOUS)
    defaults = ModelParameters(version=1, max_tokens=64, temperature=0.7)
    model = await app.models.create(replace(_model(provider.id), default_parameters=defaults, max_output_tokens=128))
    first, second = await asyncio.gather(
        app.models.prepare(model.id, overrides=ModelParameters(version=1, temperature=None, max_tokens=128)),
        app.models.prepare(model.id, overrides=ModelParameters(version=1, temperature=0)),
    )
    assert first.parameters == ModelParameters(version=1, temperature=None, max_tokens=128)
    assert first.issues == ()
    assert second.parameters == ModelParameters(version=1, temperature=0, max_tokens=64)
    assert second.issues == (ParameterIssue("temperature", "unknown"),)
    assert first.model == second.model == model
    assert (await app.models.prepare(model.id)).parameters == defaults


async def test_checks_before_secrets(app: Application) -> None:
    ref = await app.credentials.create(kind="api_key", source=_ENV)
    provider = await app.providers.create(_authenticated(ref.id))
    model = await app.models.create(
        replace(
            _model(provider.id), max_output_tokens=128, capabilities=ModelCapabilities(version=1, supports_stop=False)
        )
    )
    overrides = ModelParameters(version=1, temperature=0, max_tokens=129, stop=("end",))
    with patch.object(app.credentials, "resolve") as read:
        with pytest.raises(ModelValidationError) as failed:
            await app.models.prepare(model.id, overrides=overrides)
        assert failed.value.error is ModelCode.PARAMETERS
        assert failed.value.issues == (
            ParameterIssue("max_tokens", "above_max", 128),
            ParameterIssue("stop", "unsupported"),
        )
        off = await app.providers.update(
            provider.id, expected_revision=provider.revision, config=replace(provider.config, enabled=False)
        )
        with pytest.raises(ModelError) as disabled:
            await app.models.prepare(model.id)
        assert disabled.value.error is ModelCode.PROVIDER_DISABLED
        await app.providers.update(provider.id, expected_revision=off.revision, config=provider.config)
        await app.models.set_enabled(model.id, expected_revision=model.revision, enabled=False)
        with pytest.raises(ModelError) as disabled:
            await app.models.prepare(model.id)
        assert disabled.value.error is ModelCode.DISABLED
        read.assert_not_called()


async def _authorize(app: Application, model_id: UUID) -> AuthorizedRuntime:
    prepared = await app.models.prepare(model_id)
    return await app.models.authorize(prepared)


async def test_environment_secret_is_fresh_and_hidden(app: Application) -> None:
    ref = await app.credentials.create(kind="api_key", source=_ENV)
    provider = await app.providers.create(_authenticated(ref.id))
    with patch.object(app.credentials, "resolve", wraps=app.credentials.resolve) as read:
        model = await app.models.create(_model(provider.id))
        assert await app.models.get(model.id) == model
        assert (await app.models.list_models(selectable_only=True)).items == (model,)
        read.assert_not_called()
        prepared = await app.models.prepare(model.id)
        read.assert_not_called()
        result = await app.models.authorize(prepared)
        read.assert_awaited_once_with(ref.id, expected_kind="api_key")
    assert result.auth == _SECRET
    assert _SECRET.get_secret_value() not in repr(result)
    assert _SECRET.get_secret_value() not in str(result.auth)
    assert provider.config.base_url not in repr(result)
    await app.credentials.replace_source(ref.id, expected_revision=ref.revision, source=EnvReference("TEST_MISSING"))
    with pytest.raises(CredentialError) as missing:
        await _authorize(app, model.id)
    assert missing.value.error is CredentialCode.ENV_MISSING


async def test_failed_final_check_never_returns_secret(app: Application) -> None:
    ref = await app.credentials.create(kind="api_key", source=_ENV)
    provider = await app.providers.create(_authenticated(ref.id))
    model = await app.models.create(_model(provider.id))
    prepared = await app.models.prepare(model.id)
    failure = DatabaseOperationError(DatabaseCode.OPERATION_FAILED)
    resolve = app.credentials.resolve

    async def interrupt_after_secret(uid: UUID, *, expected_kind: str) -> SecretStr:
        secret = await resolve(uid, expected_kind=expected_kind)
        stack.enter_context(patch.object(Database, "transaction", side_effect=failure))
        return secret

    # 只在凭据服务完成后模拟数据库不可用，避免依赖仓储内部方法名或读取次数。
    with ExitStack() as stack:
        with patch.object(app.credentials, "resolve", side_effect=interrupt_after_secret) as read:
            with pytest.raises(DatabaseOperationError) as failed:
                await app.models.authorize(prepared)
            read.assert_awaited_once_with(ref.id, expected_kind="api_key")

    assert failed.value is failure
    assert (await _authorize(app, model.id)).auth == _SECRET


@pytest.mark.parametrize("invalid", ["provider", "model", "kind"])
async def test_stored_data_is_checked(app: Application, startup_settings: DatabaseSettings, invalid: str) -> None:
    ref = await app.credentials.create(kind="api_key", source=_ENV)
    provider = await app.providers.create(_authenticated(ref.id))
    model = await app.models.create(_model(provider.id))
    if invalid == "kind":
        other = await app.credentials.create(kind="password", source=_ENV)
        stmt = update(Provider).where(Provider.id == provider.id).values(credential_id=other.id)
    elif invalid == "provider":
        stmt = update(Provider).where(Provider.id == provider.id).values(protocol="unknown")
    else:
        stmt = update(Model).where(Model.id == model.id).values(capabilities={"version": 2})
    async with open_database(startup_settings) as db, db.transaction() as session:
        await session.execute(stmt)

    if invalid == "kind":
        with pytest.raises(CredentialError) as mismatch:
            await _authorize(app, model.id)
        assert mismatch.value.error is CredentialCode.KIND_MISMATCH
    else:
        with patch.object(app.credentials, "resolve") as read, pytest.raises(DatabaseOperationError) as failure:
            await _authorize(app, model.id)
        assert failure.value.error is DatabaseCode.OPERATION_FAILED
        read.assert_not_called()


async def _change_configuration(
    app: Application, change: str, model: ModelInfo, provider: ProviderInfo, ref: CredentialInfo
) -> None:
    if change == "disable":
        await app.models.set_enabled(model.id, enabled=False, expected_revision=model.revision)
    elif change == "disable_provider":
        await app.providers.update(
            provider.id, expected_revision=provider.revision, config=replace(provider.config, enabled=False)
        )
    elif change == "unrelated":
        await app.models.create(replace(model.config, remote_model_id="other"))
    elif change == "delete":
        await app.models.delete(model.id, expected_revision=model.revision)
    elif change == "move":
        other = await app.providers.create(_ANONYMOUS)
        await app.models.update(
            model.id,
            expected_revision=model.revision,
            config=replace(model.config, provider_id=other.id),
        )
    elif change in ("address", "restore"):
        new = replace(provider.config, base_url="https://other.example.test/v1")
        updated = await app.providers.update(provider.id, expected_revision=provider.revision, config=new)
        if change == "restore":
            await app.providers.update(provider.id, expected_revision=updated.revision, config=provider.config)
    elif change == "rebind":
        other_ref = await app.credentials.create(kind="api_key", source=_ENV)
        await app.providers.update(
            provider.id, expected_revision=provider.revision, config=_authenticated(other_ref.id)
        )
    elif change == "rotate":
        await app.credentials.replace_source(ref.id, expected_revision=ref.revision, source=_ENV)


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "unrelated",
        "disable",
        "disable_provider",
        "delete",
        "move",
        "address",
        "restore",
        "rebind",
        "rotate",
        "cancel",
    ],
)
async def test_changes_during_key_access(app: Application, store: SystemKeyStore, change: str) -> None:
    ref = await app.credentials.create(kind="api_key", source=_SECRET)
    provider = await app.providers.create(_authenticated(ref.id))
    model = await app.models.create(_model(provider.id))
    entered, resume = asyncio.Event(), asyncio.Event()
    load = store.for_decryption

    async def wait_for_key(key_id: str) -> MasterKey:
        entered.set()
        await resume.wait()
        return await load(key_id)

    with patch.object(store, "for_decryption", side_effect=wait_for_key) as fetch:
        async with asyncio.timeout(10):
            pending = asyncio.create_task(_authorize(app, model.id))
            try:
                await entered.wait()
                # 同一连接池只有一个连接，等待密钥期间必须允许其他操作完成。
                assert await app.models.get(model.id) == model
                await _change_configuration(app, change, model, provider, ref)
                if change == "cancel":
                    pending.cancel()
                resume.set()
                if change in ("none", "unrelated"):
                    assert (await pending).auth == _SECRET
                elif change == "cancel":
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                elif change == "rotate":
                    with pytest.raises(CredentialError) as rotated:
                        await pending
                    assert rotated.value.error is CredentialCode.CONFLICT
                else:
                    with pytest.raises(ModelError) as changed:
                        await pending
                    assert changed.value.error is ModelCode.CONFLICT
                fetch.assert_awaited_once()
            finally:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
    if change == "cancel":
        assert (await _authorize(app, model.id)).auth == _SECRET


@pytest.mark.parametrize("change", ["model", "provider", "address", "binding"])
async def test_stale_or_mixed_snapshot_rejected_before_key_lookup(app: Application, change: str) -> None:
    ref = await app.credentials.create(kind="api_key", source=_ENV)
    provider = await app.providers.create(_authenticated(ref.id))
    model = await app.models.create(_model(provider.id))
    prepared = await app.models.prepare(model.id)

    if change == "model":
        with patch("app.model_provider.model_service.datetime") as clock:
            clock.now.return_value = model.updated_at
            await app.models.update(model.id, config=model.config, expected_revision=model.revision)
    elif change == "provider":
        with patch("app.model_provider.provider_service.datetime") as clock:
            clock.now.return_value = provider.updated_at
            await app.providers.update(provider.id, config=provider.config, expected_revision=provider.revision)
    else:
        # 即使版本号相同，也不能把其他地址或凭据拼进本次授权。
        config = (
            replace(provider.config, base_url="https://other.example.test")
            if change == "address"
            else replace(provider.config, credential_id=uuid7())
        )
        prepared = replace(prepared, provider=replace(provider, config=config))

    with patch.object(app.credentials, "resolve") as read, pytest.raises(ModelError) as conflict:
        await app.models.authorize(prepared)

    read.assert_not_called()
    assert conflict.value.error is ModelCode.CONFLICT


async def test_auth_must_match_provider(app: Application) -> None:
    ref = await app.credentials.create(kind="api_key", source=_ENV)
    provider = await app.providers.create(_authenticated(ref.id))
    model = await app.models.create(_model(provider.id))
    prepared = await app.models.prepare(model.id)
    with pytest.raises(ModelValidationError):
        AuthorizedRuntime(prepared=prepared, auth="anonymous")

    public = await app.providers.create(_ANONYMOUS)
    public_model = await app.models.create(_model(public.id))
    anonymous = await app.models.prepare(public_model.id)
    with pytest.raises(ModelValidationError):
        AuthorizedRuntime(prepared=anonymous, auth=_SECRET)
