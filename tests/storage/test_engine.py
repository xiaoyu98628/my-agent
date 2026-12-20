"""使用临时 SQLite 文件验证引擎行为，离线检查 PostgreSQL 连接参数。"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.config.database import DatabaseSettings, PostgreSQLSettings, SQLiteSettings
from app.storage.engine import create_database_engine

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    settings = SQLiteSettings(path=Path("nested/agent.sqlite3"), timeout_seconds=1.25)
    resource = create_database_engine(DatabaseSettings(data_dir=tmp_path, sqlite=settings))
    try:
        yield resource
    finally:
        await resource.dispose()


async def test_sqlite_opens_lazily(engine: AsyncEngine, tmp_path: Path) -> None:
    target = tmp_path / "nested" / "agent.sqlite3"
    assert target.parent.is_dir()
    assert not target.exists()

    async with engine.connect() as connection:
        assert (await connection.exec_driver_sql("SELECT 1")).scalar_one() == 1
    assert target.is_file()


async def test_sqlite_connection_settings_survive_pool_replacement(engine: AsyncEngine) -> None:
    async def check_connection() -> None:
        async with engine.connect() as connection:
            assert (await connection.exec_driver_sql("PRAGMA foreign_keys")).scalar_one() == 1
            assert (await connection.exec_driver_sql("PRAGMA busy_timeout")).scalar_one() == 1250

    await check_connection()
    await engine.dispose()
    await check_connection()


async def test_foreign_key_failure_rolls_back_and_hides_parameters(engine: AsyncEngine) -> None:
    async with engine.begin() as connection:
        await connection.exec_driver_sql("CREATE TABLE parent (id TEXT PRIMARY KEY)")
        await connection.exec_driver_sql("CREATE TABLE child (parent_id TEXT REFERENCES parent(id))")

    marker = "private-test-parameter"
    with pytest.raises(IntegrityError) as failure:
        async with engine.begin() as connection:
            await connection.exec_driver_sql("INSERT INTO parent VALUES (?)", ("valid",))
            await connection.exec_driver_sql("INSERT INTO child VALUES (?)", (marker,))

    assert marker not in str(failure.value)
    async with engine.connect() as connection:
        assert (await connection.exec_driver_sql("SELECT count(*) FROM parent")).scalar_one() == 0


async def test_sqlite_ddl_is_transactional(engine: AsyncEngine) -> None:
    # 首条语句必须是 DDL，避免前置 INSERT 隐式开启事务而掩盖问题。
    async with engine.connect() as connection:
        await connection.exec_driver_sql("CREATE TABLE draft (id INTEGER PRIMARY KEY)")
        await connection.rollback()

    async with engine.connect() as connection:
        result = await connection.exec_driver_sql("SELECT name FROM sqlite_master WHERE name = 'draft'")
        assert result.first() is None


async def test_single_connection_waits_for_release(engine: AsyncEngine) -> None:
    started = asyncio.Event()
    acquired = asyncio.Event()

    async def borrow() -> None:
        started.set()
        async with engine.connect():
            acquired.set()

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        async with engine.connect():
            task = tasks.create_task(borrow())
            await started.wait()
            done, _ = await asyncio.wait([task], timeout=0.1)
            assert not done
            assert not acquired.is_set()

    assert acquired.is_set()


async def test_postgresql_pool_and_driver_options(tmp_path: Path) -> None:
    selected = PostgreSQLSettings(
        host="db.example.test",
        database="agent_test",
        username="demo",
        connect_timeout_seconds=7,
        pool_size=3,
        max_overflow=1,
        pool_pre_ping=False,
    )
    directory = tmp_path / "unused"
    settings = DatabaseSettings(data_dir=directory, driver="postgresql", postgresql=selected)

    with patch("app.storage.engine.create_async_engine", wraps=create_async_engine) as factory:
        resource = create_database_engine(settings)

    try:
        options = factory.call_args.kwargs
        assert resource.url == settings.url
        assert options["pool_size"] == 3
        assert options["max_overflow"] == 1
        assert options["pool_pre_ping"] is False
        assert options["hide_parameters"] is True
        assert not directory.exists()

        # 在驱动边界截断连接，验证 SQLAlchemy 实际传递的参数，不发起网络请求。
        with patch("asyncpg.connect", new_callable=AsyncMock, side_effect=RuntimeError("offline")) as connect:
            with pytest.raises(RuntimeError, match="offline"):
                async with resource.connect():
                    pytest.fail("测试不应连接 PostgreSQL")
            connect.assert_awaited_once()
            call = connect.await_args
            assert call is not None
            assert call.kwargs["timeout"] == 7
            assert call.kwargs["host"] == selected.host
    finally:
        await resource.dispose()
