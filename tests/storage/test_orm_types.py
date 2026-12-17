"""验证 UTC 时间在 SQLite 的存取、查询和事务回滚，以及 asyncpg 方言的转换规则。"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, tzinfo
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import insert, select, text
from sqlalchemy.dialects.postgresql import asyncpg
from sqlalchemy.exc import StatementError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.schema import CreateTable

from app.config.database import DatabaseSettings
from app.storage.database import Database, open_database
from app.storage.orm.types import UTCDateTime


class _Base(DeclarativeBase):
    pass


class _Event(_Base):
    __tablename__ = "test_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    happened_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class _UnknownOffset(tzinfo):
    def utcoffset(self, dt: datetime | None) -> None:
        return None

    def tzname(self, dt: datetime | None) -> None:
        return None

    def dst(self, dt: datetime | None) -> None:
        return None


@pytest_asyncio.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    async with open_database(DatabaseSettings(), data_dir=tmp_path) as resource:
        async with resource.transaction() as session:
            connection = await session.connection()
            await connection.run_sync(_Base.metadata.create_all)
        yield resource


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("local", "utc"),
    [
        ("2026-01-01T00:30:00.123456+08:00", "2025-12-31T16:30:00.123456Z"),
        ("2026-12-31T23:45:00.000001-03:30", "2027-01-01T03:15:00.000001Z"),
        ("2026-02-01T10:00:00Z", "2026-02-01T10:00:00Z"),
    ],
)
async def test_sqlite_utc_round_trip(database: Database, local: str, utc: str) -> None:
    original = datetime.fromisoformat(local)
    expected = datetime.fromisoformat(utc)
    async with database.transaction() as session:
        session.add(_Event(id=1, happened_at=original))

    # 使用新 Session 避免直接读到首次写入时的 ORM 对象。
    async with database.transaction() as session:
        raw = await session.scalar(text("SELECT happened_at FROM test_events WHERE id = 1"))
        assert datetime.fromisoformat(raw) == expected.replace(tzinfo=None)
        loaded = await session.scalar(select(_Event.happened_at).where(_Event.id == 1))
        assert loaded is not None
        assert loaded == expected
        assert loaded.tzinfo is UTC


@pytest.mark.asyncio
async def test_sqlite_comparison_and_null(database: Database) -> None:
    async with database.transaction() as session:
        session.add_all([_Event(id=1, happened_at=datetime(2026, 1, 1, tzinfo=UTC)), _Event(id=2, happened_at=None)])

    async with database.transaction() as session:
        same_instant = datetime.fromisoformat("2026-01-01T05:45:00+05:45")
        assert list(await session.scalars(select(_Event.id).where(_Event.happened_at == same_instant))) == [1]
        assert (await session.scalars(select(_Event.happened_at).where(_Event.id == 2))).one() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("invalid", "error"),
    [
        (datetime(2026, 1, 1), ValueError),
        (datetime(2026, 1, 1, tzinfo=_UnknownOffset()), ValueError),
        ("2026-01-01T00:00:00Z", TypeError),
    ],
)
async def test_invalid_time_rolls_back_prior_write(database: Database, invalid: object, error: type[Exception]) -> None:
    with pytest.raises(StatementError) as failure:
        async with database.transaction() as session:
            session.add(_Event(id=1, happened_at=datetime(2026, 1, 1, tzinfo=UTC)))
            await session.flush()
            await session.execute(insert(_Event).values(id=2, happened_at=invalid))

    assert isinstance(failure.value.orig, error)
    async with database.transaction() as session:
        assert list(await session.scalars(select(_Event.id))) == []


def test_asyncpg_timestamp_with_time_zone() -> None:
    dialect = asyncpg.dialect()
    ddl = str(CreateTable(_Base.metadata.tables["test_events"]).compile(dialect=dialect))
    assert "happened_at TIMESTAMP WITH TIME ZONE" in ddl

    # 离线执行 SQLAlchemy 为 asyncpg 适配后的转换器，不建立网络连接。
    column_type = UTCDateTime().dialect_impl(dialect)
    bind = column_type.bind_processor(dialect)
    read = column_type.result_processor(dialect, None)
    assert bind is not None and read is not None
    original = datetime.fromisoformat("2026-01-01T01:30:00.123456+02:00")
    expected = datetime.fromisoformat("2025-12-31T23:30:00.123456Z")
    for convert in (bind, read):
        converted = convert(original)
        assert isinstance(converted, datetime)
        assert converted == expected
        assert converted.tzinfo is UTC
        assert convert(None) is None
        with pytest.raises(ValueError, match="时区"):
            convert(datetime(2026, 1, 1))
