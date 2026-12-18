"""在隔离 SQLite 数据库验证供应商、模型配置和引用完整性。"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid7

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from app.config.database import DatabaseSettings
from app.model_provider.persistence.models import Model, Provider
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseConstraintError
from app.storage.orm.base import Base

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    async with open_database(DatabaseSettings(), data_dir=tmp_path) as resource:
        async with resource.transaction() as session:
            connection = await session.connection()
            await connection.run_sync(Base.metadata.create_all)
        yield resource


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
