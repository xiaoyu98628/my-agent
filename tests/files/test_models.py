"""验证对象库单例、绑定字段的组合约束以及非法更新后的事务回滚。"""

from datetime import UTC, datetime
from itertools import product
from uuid import uuid7

import pytest
from sqlalchemy import insert, select, update

from app.files.persistence.models import FileStoreMetadata
from app.storage.database import Database
from app.storage.errors import DatabaseConstraintError

pytestmark = pytest.mark.asyncio


async def test_schema_only_has_no_seed_and_accepts_only_one_slot(database: Database) -> None:
    now = datetime.now(UTC)
    statement = insert(FileStoreMetadata).values(state="unbound", created_at=now, updated_at=now)

    # 此 fixture 只按 ORM 建表，初始化记录由 Alembic 的独立测试验证。
    async with database.transaction() as session:
        assert await session.get(FileStoreMetadata, 1) is None
        await session.execute(statement.values(slot=1))

    for slot in (0, 1, 2, None):
        with pytest.raises(DatabaseConstraintError):
            async with database.transaction() as session:
                await session.execute(statement.values(slot=slot))

    async with database.transaction() as session:
        row = (await session.scalars(select(FileStoreMetadata))).one()
        assert (row.slot, row.state, row.revision) == (1, "unbound", 1)
        assert row.store_id is row.format_version is None


@pytest.mark.parametrize("state", ["unbound", "initializing", "ready", "unknown", None])
async def test_only_complete_bindings_are_allowed(database: Database, state: str | None) -> None:
    now = datetime.now(UTC)
    identity = uuid7()
    valid = {"unbound": (None, None), "initializing": (identity, 1), "ready": (identity, 1)}
    async with database.transaction() as session:
        session.add(FileStoreMetadata(slot=1, state="unbound", created_at=now, updated_at=now))

    for store_id, version in product((None, identity), (None, 1)):
        change = (
            update(FileStoreMetadata)
            .where(FileStoreMetadata.slot == 1)
            .values(
                state=state,
                store_id=store_id,
                format_version=version,
            )
        )
        if state is not None and (store_id, version) == valid.get(state):
            async with database.transaction() as session:
                await session.execute(change)
        else:
            with pytest.raises(DatabaseConstraintError):
                async with database.transaction() as session:
                    await session.execute(change)

    async with database.transaction() as session:
        row = await session.get(FileStoreMetadata, 1)
        assert row is not None
        expected = state if state in valid else "unbound"
        assert row.state == expected
        assert (row.store_id, row.format_version) == valid[expected]


async def test_invalid_format_version_rolls_back_identity_change(database: Database) -> None:
    now = datetime.now(UTC)
    identity = uuid7()
    async with database.transaction() as session:
        session.add(
            FileStoreMetadata(
                slot=1,
                store_id=identity,
                state="ready",
                format_version=1,
                created_at=now,
                updated_at=now,
            )
        )
        sqlite = session.get_bind().dialect.name == "sqlite"

    versions: list[int | float | str] = [0, -1]
    if sqlite:
        versions.extend((1.5, "invalid"))
    change = update(FileStoreMetadata).where(FileStoreMetadata.slot == 1)
    for version in versions:
        with pytest.raises(DatabaseConstraintError):
            async with database.transaction() as session:
                await session.execute(change.values(store_id=uuid7(), revision=2))
                await session.execute(change.values(format_version=version))

    async with database.transaction() as session:
        row = await session.get(FileStoreMetadata, 1)
        assert row is not None
        assert (row.store_id, row.format_version, row.revision) == (identity, 1, 1)
