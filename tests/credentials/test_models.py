"""验证凭据来源互斥、密文加载、数据约束和来源切换的原子性。"""

from datetime import UTC, datetime
from itertools import product
from typing import Literal
from uuid import uuid7

import pytest
from sqlalchemy import insert, inspect, select, update
from sqlalchemy.dialects.postgresql import asyncpg
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import undefer
from sqlalchemy.schema import CreateTable

from app.credentials.persistence.models import Credential
from app.storage.database import Database
from app.storage.errors import DatabaseConstraintError
from app.storage.orm.base import Base

_ENV_NAME = "DEMO_PROVIDER_TOKEN"
_SEALED = b"\x00\xffmock\x00"


def _credential(source: Literal["env", "encrypted"]) -> Credential:
    now = datetime.now(UTC)
    row = Credential(id=uuid7(), kind="api_key", source=source, created_at=now, updated_at=now)
    if source == "env":
        row.env_name = _ENV_NAME
    else:
        row.key_id = "test-key"
        row.format_version = 1
        row.sealed_secret = _SEALED
    return row


@pytest.mark.asyncio
async def test_env_reference_can_be_reused_without_storing_secret(database: Database) -> None:
    first, second = _credential("env"), _credential("env")
    async with database.transaction() as session:
        session.add_all([first, second])

    async with database.transaction() as session:
        rows = list(await session.scalars(select(Credential).options(undefer(Credential.sealed_secret))))
        assert len(rows) == 2
        assert {row.id for row in rows} == {first.id, second.id}
        for row in rows:
            assert (row.kind, row.source, row.env_name) == ("api_key", "env", _ENV_NAME)
            assert (row.key_id, row.format_version, row.sealed_secret) == (None, None, None)


@pytest.mark.asyncio
async def test_secret_requires_explicit_load_in_new_session(database: Database) -> None:
    original = _credential("encrypted")
    async with database.transaction() as session:
        session.add(original)

    # 分别使用新 Session，避免已加载的密文从身份映射中返回。
    async with database.transaction() as session:
        row = await session.get(Credential, original.id)
        assert row is not None
        assert (row.env_name, row.key_id, row.format_version) == (None, "test-key", 1)
        assert "sealed_secret" in inspect(row).unloaded
        with pytest.raises(InvalidRequestError, match="raiseload"):
            _ = row.sealed_secret

    async with database.transaction() as session:
        row = await session.get(Credential, original.id, options=[undefer(Credential.sealed_secret)])
        assert row is not None
        assert row.sealed_secret == _SEALED
        assert row.created_at == original.created_at and row.created_at.tzinfo is UTC


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["env", "encrypted", "unknown", None])
async def test_only_complete_source_combinations_allowed(database: Database, source: str | None) -> None:
    valid = {"env": (_ENV_NAME, None, None, None), "encrypted": (None, "test-key", 1, _SEALED)}
    now = datetime.now(UTC)
    for fields in product((None, _ENV_NAME), (None, "test-key"), (None, 1), (None, _SEALED)):
        statement = insert(Credential).values(
            id=uuid7(),
            kind="api_key",
            source=source,
            env_name=fields[0],
            key_id=fields[1],
            format_version=fields[2],
            sealed_secret=fields[3],
            created_at=now,
            updated_at=now,
        )
        if source is not None and fields == valid.get(source):
            async with database.transaction() as session:
                await session.execute(statement)
        else:
            with pytest.raises(DatabaseConstraintError):
                async with database.transaction() as session:
                    await session.execute(statement)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("kind", ""),
        ("kind", " api_key"),
        ("env_name", ""),
        ("env_name", "DEMO_TOKEN "),
        ("env_name", "DEMO_TOKEN=example"),
        ("key_id", ""),
        ("key_id", " test-key"),
        ("format_version", 0),
        ("format_version", -1),
        ("sealed_secret", b""),
    ],
)
async def test_invalid_field_rejected_on_update(database: Database, field: str, value: object) -> None:
    original = _credential("env" if field == "env_name" else "encrypted")
    async with database.transaction() as session:
        session.add(original)

    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await session.execute(update(Credential).where(Credential.id == original.id).values({field: value}))


@pytest.mark.asyncio
async def test_source_switch_rolls_back_or_replaces_all_fields(database: Database) -> None:
    original = _credential("encrypted")
    async with database.transaction() as session:
        session.add(original)

    change = update(Credential).where(Credential.id == original.id)
    switch = change.values(source="env", env_name=_ENV_NAME)
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await session.execute(change.values(key_id="replacement"))
            await session.execute(switch)

    query = select(Credential).where(Credential.id == original.id).options(undefer(Credential.sealed_secret))
    async with database.transaction() as session:
        before = (await session.scalars(query)).one()
        assert (before.source, before.key_id, before.sealed_secret) == ("encrypted", "test-key", _SEALED)
        await session.execute(switch.values(key_id=None, format_version=None, sealed_secret=None))

    async with database.transaction() as session:
        after = (await session.scalars(query)).one()
        assert (after.source, after.env_name) == ("env", _ENV_NAME)
        assert (after.key_id, after.format_version, after.sealed_secret) == (None, None, None)


def test_postgresql_credential_schema() -> None:
    table = Base.metadata.tables[Credential.__tablename__]
    ddl = str(CreateTable(table).compile(dialect=asyncpg.dialect()))
    assert "id UUID NOT NULL" in ddl
    assert "sealed_secret BYTEA" in ddl
    assert "created_at TIMESTAMP WITH TIME ZONE NOT NULL" in ddl
    assert "ck_credentials_source_fields" in ddl
