"""在 SQLite 和 PostgreSQL 隔离表中验证供应商认证、凭据引用、模型规格和 JSON 配置。"""

from datetime import UTC, datetime
from uuid import UUID, uuid7

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from app.credentials.persistence.models import Credential
from app.model_provider.capabilities import ModelCapabilities
from app.model_provider.compatibility import ParameterIssue, check_model_parameters
from app.model_provider.parameters import ModelParameters
from app.model_provider.persistence.models import Model, Provider
from app.storage.database import Database
from app.storage.errors import DatabaseConstraintError

pytestmark = pytest.mark.asyncio


def _provider() -> Provider:
    now = datetime.now(UTC)
    return Provider(
        id=uuid7(),
        name="模拟服务",
        protocol="chat_completions",
        base_url="https://gateway.example.test/v1",
        created_at=now,
        updated_at=now,
    )


def _model(provider_id: UUID) -> Model:
    now = datetime.now(UTC)
    return Model(
        id=uuid7(),
        provider_id=provider_id,
        remote_model_id="example-chat",
        display_name="测试模型",
        enabled=False,
        created_at=now,
        updated_at=now,
    )


@pytest_asyncio.fixture
async def provider_id(database: Database) -> UUID:
    provider = _provider()
    async with database.transaction() as session:
        session.add(provider)
    return provider.id


@pytest_asyncio.fixture
async def credential_id(database: Database) -> UUID:
    now = datetime.now(UTC)
    credential = Credential(
        id=uuid7(),
        kind="api_key",
        source="env",
        env_name="DEMO_PROVIDER_TOKEN",
        created_at=now,
        updated_at=now,
    )
    async with database.transaction() as session:
        session.add(credential)
    return credential.id


async def test_new_providers_default_to_disabled_and_allow_multiple_null_references(database: Database) -> None:
    async with database.transaction() as session:
        session.add_all([_provider(), _provider()])

    async with database.transaction() as session:
        rows = list(await session.scalars(select(Provider)))
        assert len(rows) == 2
        assert all(row.enabled is False and row.auth_type == "api_key" and row.credential_id is None for row in rows)


async def test_enabling_without_explicit_auth_requires_credential(database: Database) -> None:
    provider = _provider()
    provider.enabled = True
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(provider)


@pytest.mark.parametrize(
    ("auth_type", "enabled", "has_credential", "accepted"),
    [
        ("none", False, False, True),
        ("none", True, False, True),
        ("none", False, True, False),
        ("none", True, True, False),
        ("api_key", False, False, True),
        ("api_key", True, False, False),
        ("api_key", False, True, True),
        ("api_key", True, True, True),
        ("bearer", True, True, False),
        ("x_api_key", True, True, False),
        ("unknown", False, False, False),
    ],
)
async def test_authentication_rules(
    database: Database,
    provider_id: UUID,
    credential_id: UUID,
    auth_type: str,
    enabled: bool,
    has_credential: bool,
    accepted: bool,
) -> None:
    reference = credential_id if has_credential else None
    change = (
        update(Provider)
        .where(Provider.id == provider_id)
        .values(auth_type=auth_type, enabled=enabled, credential_id=reference)
    )
    if accepted:
        async with database.transaction() as session:
            await session.execute(change)
    else:
        with pytest.raises(DatabaseConstraintError):
            async with database.transaction() as session:
                await session.execute(change)

    async with database.transaction() as session:
        row = await session.get(Provider, provider_id)
        assert row is not None
        expected = (auth_type, enabled, reference) if accepted else ("api_key", False, None)
        assert (row.auth_type, row.enabled, row.credential_id) == expected


async def test_unknown_credential_rejected(database: Database) -> None:
    provider = _provider()
    provider.auth_type = "api_key"
    provider.credential_id = uuid7()
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(provider)


async def test_credential_is_exclusive_and_survives_provider_deletion(database: Database, credential_id: UUID) -> None:
    first, other = _provider(), _provider()
    for provider in (first, other):
        provider.auth_type = "api_key"
        provider.credential_id = credential_id
        provider.enabled = True
    async with database.transaction() as session:
        session.add(first)

    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(other)

    remove = delete(Credential).where(Credential.id == credential_id)
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await session.execute(remove)

    # 外键方向决定删除供应商不会自动清理凭据，业务操作需要显式清理。
    async with database.transaction() as session:
        await session.execute(delete(Provider).where(Provider.id == first.id))
        assert await session.get(Credential, credential_id) is not None
        await session.execute(remove)

    async with database.transaction() as session:
        assert await session.get(Credential, credential_id) is None


async def test_detaching_credential_requires_disabling_and_preserves_model_state(
    database: Database, credential_id: UUID
) -> None:
    provider = _provider()
    provider.auth_type = "api_key"
    provider.credential_id = credential_id
    provider.enabled = True
    model = _model(provider.id)
    model.enabled = True
    async with database.transaction() as session:
        session.add(provider)
        await session.flush()
        session.add(model)

    detach = update(Provider).where(Provider.id == provider.id).values(credential_id=None)
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await session.execute(detach)
    async with database.transaction() as session:
        await session.execute(detach.values(enabled=False))
    async with database.transaction() as session:
        saved = await session.get(Provider, provider.id)
        assert saved is not None and saved.enabled is False and saved.credential_id is None
        assert await session.scalar(select(Model.enabled).where(Model.id == model.id)) is True


async def test_remote_id_unique_only_within_provider(database: Database, provider_id: UUID) -> None:
    other = _provider()
    async with database.transaction() as session:
        session.add(other)
        await session.flush()
        session.add_all([_model(provider_id), _model(other.id)])

    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(_model(provider_id))

    async with database.transaction() as session:
        rows = list(await session.scalars(select(Model)))
        assert len(rows) == 2
        assert {row.provider_id for row in rows} == {provider_id, other.id}
        assert all(
            row.enabled is False and row.context_window is None and row.max_output_tokens is None for row in rows
        )


async def test_missing_provider_rejected(database: Database) -> None:
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(_model(uuid7()))


async def test_provider_delete_requires_removing_models_first(database: Database, provider_id: UUID) -> None:
    async with database.transaction() as session:
        session.add(_model(provider_id))

    removal = delete(Provider).where(Provider.id == provider_id)
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await session.execute(removal)

    async with database.transaction() as session:
        assert (await session.scalars(select(Model.provider_id))).one() == provider_id
        await session.execute(delete(Model).where(Model.provider_id == provider_id))
        await session.execute(removal)

    async with database.transaction() as session:
        assert await session.get(Provider, provider_id) is None


@pytest.mark.parametrize("field", ["name", "protocol", "base_url"])
async def test_provider_rejects_blank_fields(database: Database, provider_id: UUID, field: str) -> None:
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await session.execute(update(Provider).where(Provider.id == provider_id).values({field: "   "}))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("remote_model_id", ""),
        ("remote_model_id", " example-chat "),
        ("display_name", "  "),
        ("context_window", 0),
        ("max_output_tokens", -1),
    ],
)
async def test_invalid_model_settings(database: Database, provider_id: UUID, field: str, value: object) -> None:
    async with database.transaction() as session:
        session.add(_model(provider_id))

    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await session.execute(update(Model).where(Model.provider_id == provider_id).values({field: value}))


async def test_validated_capabilities_survive_json_storage(database: Database, provider_id: UUID) -> None:
    caps = ModelCapabilities.model_validate(
        {
            "version": 1,
            "input_modalities": ["text", "image"],
            "tool_calling": True,
            "native_web_search": False,
            "reasoning": {"supported": True, "efforts": ["low", "high"]},
            "sampling": {"temperature": {"supported": True, "min": 0.0}, "top_k": {"supported": False}},
        }
    )
    model = _model(provider_id)
    model.capabilities = caps.model_dump(mode="json", exclude_none=True)
    async with database.transaction() as session:
        session.add(model)

    # 在新事务中读取数据库实际返回的字典，防止意外双重编码或丢失显式假值。
    async with database.transaction() as session:
        data = (await session.scalars(select(Model.capabilities).where(Model.id == model.id))).one()
    assert isinstance(data, dict)
    assert data["input_modalities"] == ["text", "image"]
    assert data["native_web_search"] is False
    assert "streaming" not in data
    assert ModelCapabilities.model_validate(data) == caps


async def test_validated_parameters_survive_json_storage_and_override(database: Database, provider_id: UUID) -> None:
    defaults = ModelParameters.model_validate(
        {
            "version": 1,
            "temperature": 0.7,
            "top_p": 0.9,
            "stop": ["\n\n", " END"],
            "seed": 0,
            "reasoning": {"effort": "medium"},
        }
    )
    model = _model(provider_id)
    model.default_parameters = defaults.model_dump(mode="json", exclude_none=True)
    async with database.transaction() as session:
        session.add(model)

    async with database.transaction() as session:
        stored = await session.get(Model, model.id)
        assert stored is not None
        loaded = ModelParameters.model_validate(stored.default_parameters)
        assert loaded == defaults
        patch = ModelParameters.model_validate(
            {"version": 1, "temperature": 0.0, "top_p": None, "stop": [], "reasoning": {"budget_tokens": 512}}
        )
        updated = loaded.with_overrides(patch)
        stored.default_parameters = updated.model_dump(mode="json", exclude_none=True)

    async with database.transaction() as session:
        data = (await session.scalars(select(Model.default_parameters).where(Model.id == model.id))).one()
    assert data == {"version": 1, "temperature": 0.0, "seed": 0, "stop": [], "reasoning": {"budget_tokens": 512}}
    assert ModelParameters.model_validate(data) == updated


async def test_check_parameters_after_loading_and_overriding_defaults(database: Database, provider_id: UUID) -> None:
    model = _model(provider_id)
    model.max_output_tokens = 1024
    model.capabilities = {
        "version": 1,
        "supports_stop": False,
        "sampling": {
            "frequency_penalty": {"supported": True, "min": -0.5},
            "presence_penalty": {"supported": False},
            "seed": {"supported": True, "max": 0},
        },
    }
    model.default_parameters = {"version": 1, "max_tokens": 512, "seed": 0, "frequency_penalty": -0.5}
    async with database.transaction() as session:
        session.add(model)

    async with database.transaction() as session:
        stored = await session.get(Model, model.id)
        assert stored is not None
        caps = ModelCapabilities.model_validate(stored.capabilities)
        defaults = ModelParameters.model_validate(stored.default_parameters)
        maximum = stored.max_output_tokens

    assert check_model_parameters(defaults, capabilities=caps, max_output_tokens=maximum) == ()
    agent = defaults.with_overrides(ModelParameters(version=1, max_tokens=1025, presence_penalty=0.0, stop=("END",)))
    assert check_model_parameters(agent, capabilities=caps, max_output_tokens=maximum) == (
        ParameterIssue("presence_penalty", "unsupported"),
        ParameterIssue("max_tokens", "above_max", 1024),
        ParameterIssue("stop", "unsupported"),
    )
    # 本次请求清除上层不兼容的配置，只报告最终生效参数中的问题。
    request = agent.with_overrides(ModelParameters(version=1, max_tokens=1024, presence_penalty=None, stop=(), seed=1))
    assert check_model_parameters(request, capabilities=caps, max_output_tokens=maximum) == (
        ParameterIssue("seed", "above_max", 0),
    )


async def test_model_settings_round_trip_and_replacement(database: Database, provider_id: UUID) -> None:
    model = _model(provider_id)
    model.context_window = 8192
    model.max_output_tokens = 2048
    model.capabilities = {
        "version": 1,
        "input_modalities": ["text", "image"],
        "tool_calling": False,
        "reasoning": {"supported": True, "efforts": ["low", "high"]},
    }
    model.default_parameters = {"version": 1, "temperature": 0.0, "reasoning": {"effort": "low"}}
    async with database.transaction() as session:
        session.add(model)

    async with database.transaction() as session:
        saved = await session.get(Model, model.id)
        assert saved is not None
        assert (saved.context_window, saved.max_output_tokens) == (8192, 2048)
        assert saved.capabilities == model.capabilities
        assert saved.default_parameters == model.default_parameters
        assert saved.capabilities is not None and saved.capabilities["tool_calling"] is False
        saved.capabilities = {"version": 1, "streaming": True}
        saved.default_parameters = {"version": 1, "temperature": 0.4}

    async with database.transaction() as session:
        updated = await session.get(Model, model.id)
        assert updated is not None
        assert updated.capabilities == {"version": 1, "streaming": True}
        assert updated.default_parameters == {"version": 1, "temperature": 0.4}


async def test_missing_and_cleared_settings_are_sql_null(database: Database, provider_id: UUID) -> None:
    model = _model(provider_id)
    model.capabilities = None
    model.default_parameters = None
    async with database.transaction() as session:
        session.add(model)

    # ORM 读取 SQL NULL 和 JSON null 都可能得到 None，需直接验证 SQL 谓词。
    missing = select(Model.id).where(Model.capabilities.is_(None), Model.default_parameters.is_(None))
    async with database.transaction() as session:
        assert (await session.scalars(missing)).one() == model.id
        await session.execute(
            update(Model)
            .where(Model.id == model.id)
            .values(
                capabilities={"version": 1, "streaming": False}, default_parameters={"version": 1, "temperature": 0.0}
            )
        )
    async with database.transaction() as session:
        assert await session.scalar(missing) is None
        await session.execute(
            update(Model).where(Model.id == model.id).values(capabilities=None, default_parameters=None)
        )
    async with database.transaction() as session:
        assert (await session.scalars(missing)).one() == model.id
