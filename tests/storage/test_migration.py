"""验证 SQLite 和 PostgreSQL 启动迁移的安全边界、事务回滚与并发互斥。"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, inspect
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.config.database import DatabaseSettings, SQLiteSettings
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseMigrationError, DatabaseOperationError, DatabaseSchemaError
from app.storage.migration import ensure_database_schema
from app.storage.model_registry import load_model_metadata
from app.storage.schema import check_schema_version, load_migration_history
from app.storage.session import create_session_factory

pytestmark = pytest.mark.asyncio

type Engines = tuple[AsyncEngine, AsyncEngine]


def _database(engine: AsyncEngine) -> Database:
    return Database(create_session_factory(engine))


async def _tables(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as connection:
        return set(await connection.run_sync(lambda conn: inspect(conn).get_table_names()))


async def _versions(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as connection:
        rows = await connection.exec_driver_sql("SELECT version_num FROM alembic_version ORDER BY version_num")
        return list(rows.scalars())


async def _seed_old_database(engine: AsyncEngine, config: Config) -> str:
    def seed(connection: Connection) -> None:
        config.attributes["connection"] = connection
        command.upgrade(config, "+1")
        connection.exec_driver_sql(
            """INSERT INTO credentials (id, kind, source, env_name, created_at, updated_at)
               VALUES ('00000000000000000000000000000001', 'api_key', 'env', 'TEST_ENV',
                       CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"""
        )

    async with engine.begin() as connection:
        await connection.run_sync(seed)
    (revision,) = await _versions(engine)
    return revision


async def _assert_seed_preserved(engine: AsyncEngine) -> None:
    async with engine.connect() as connection:
        assert (await connection.exec_driver_sql("SELECT env_name FROM credentials")).scalar_one() == "TEST_ENV"


async def test_first_start_commits_schema_and_repeat_is_a_noop(startup_engines: Engines) -> None:
    first, second = startup_engines
    history = await load_migration_history()
    with patch.object(command, "upgrade", wraps=command.upgrade) as upgrade:
        await ensure_database_schema(_database(first))
        assert await _tables(second) == set(load_model_metadata().tables) | {"alembic_version"}
        assert await _versions(second) == [history.head]
        await ensure_database_schema(_database(second))
        upgrade.assert_called_once()
        assert upgrade.call_args.args[1] == history.head


async def test_upgrade_preserves_existing_data(startup_engines: Engines, project_config: Config) -> None:
    first, second = startup_engines
    previous = await _seed_old_database(first, project_config)
    assert previous in (await load_migration_history()).ancestors
    await ensure_database_schema(_database(second))
    await check_schema_version(_database(first))
    await _assert_seed_preserved(first)


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE business_data (id INTEGER)",
        "CREATE VIEW business_view AS SELECT 1",
        "CREATE TABLE alembic_version (version_num VARCHAR(32))",
    ],
    ids=["table", "view", "empty-version-table"],
)
async def test_unversioned_objects_prevent_initialization(startup_engines: Engines, statement: str) -> None:
    first, second = startup_engines
    async with first.begin() as connection:
        await connection.exec_driver_sql(statement)
    before = await _tables(first)
    with patch.object(command, "upgrade") as upgrade, pytest.raises(DatabaseSchemaError, match="拒绝自动初始化"):
        await ensure_database_schema(_database(second))
    upgrade.assert_not_called()
    assert await _tables(first) == before


@pytest.mark.parametrize("extra_head", [False, True], ids=["unknown", "multiple"])
async def test_invalid_versions_are_never_upgraded(startup_engines: Engines, extra_head: bool) -> None:
    first, second = startup_engines
    await ensure_database_schema(_database(first))
    async with first.begin() as connection:
        if extra_head:
            await connection.exec_driver_sql("INSERT INTO alembic_version VALUES ('other')")
        else:
            await connection.exec_driver_sql("UPDATE alembic_version SET version_num = 'unknown'")
    before = await _versions(first)
    with patch.object(command, "upgrade") as upgrade, pytest.raises(DatabaseSchemaError):
        await ensure_database_schema(_database(second))
    upgrade.assert_not_called()
    assert await _versions(first) == before


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        ("script", DatabaseMigrationError),
        ("sql", DatabaseOperationError),
        ("postcheck", DatabaseSchemaError),
        ("cancel", asyncio.CancelledError),
    ],
)
async def test_failed_upgrade_rolls_back_and_releases_locks(
    startup_engines: Engines, project_config: Config, failure: str, error: type[BaseException]
) -> None:
    first, second = startup_engines
    previous = await _seed_old_database(first, project_config)
    original = command.upgrade
    script_error = RuntimeError("private-script-marker")

    def fail_after_upgrade(config: Config, target: str) -> None:
        # 故障发生在真实 DDL 和数据更新之后，能检测迁移是否提前提交。
        original(config, target)
        connection: Connection = config.attributes["connection"]
        connection.exec_driver_sql("UPDATE credentials SET env_name = 'CHANGED'")
        if failure == "script":
            raise script_error
        if failure == "cancel":
            raise asyncio.CancelledError
        if failure == "sql":
            connection.exec_driver_sql("SELECT * FROM missing_table")
        else:
            connection.exec_driver_sql("DELETE FROM alembic_version")

    with patch.object(command, "upgrade", side_effect=fail_after_upgrade), pytest.raises(error) as caught:
        await ensure_database_schema(_database(first))
    if failure == "script":
        assert caught.value.__cause__ is script_error
        assert "private-script-marker" not in str(caught.value)

    assert await _tables(second) == {"credentials", "alembic_version"}
    assert await _versions(second) == [previous]
    await _assert_seed_preserved(second)
    async with asyncio.timeout(5):
        await ensure_database_schema(_database(second))
    await check_schema_version(_database(first))
    await _assert_seed_preserved(first)


async def test_concurrent_startup_reads_committed_version_after_lock(startup_engines: Engines) -> None:
    first, second = startup_engines
    ready = asyncio.Event()
    waiting = asyncio.Event()
    release = asyncio.Event()

    class PausedCommit(Database):
        @asynccontextmanager
        async def transaction(self) -> AsyncGenerator[AsyncSession]:
            # 放大迁移完成到事务提交之间的窗口，保留真实数据库锁。
            async with super().transaction() as session:
                yield session
                ready.set()
                await release.wait()

    @event.listens_for(second.sync_engine, "before_cursor_execute")
    def observe(_conn: Connection, _cursor: object, sql: str, *_args: object) -> None:
        if sql == "BEGIN IMMEDIATE" or "pg_advisory_xact_lock" in sql:
            waiting.set()

    with patch.object(command, "upgrade", wraps=command.upgrade) as upgrade:
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            group.create_task(ensure_database_schema(PausedCommit(create_session_factory(first))))
            await ready.wait()
            other = group.create_task(ensure_database_schema(_database(second)))
            await waiting.wait()
            done, _ = await asyncio.wait([other], timeout=0.1)
            assert not done
            release.set()
        upgrade.assert_called_once()
    await check_schema_version(_database(second))


async def test_startup_options_do_not_leak_to_business_transactions(startup_engines: Engines) -> None:
    engine, _ = startup_engines
    database = _database(engine)
    if engine.dialect.name == "postgresql":
        async with engine.connect() as connection:
            before = (await connection.exec_driver_sql("SHOW lock_timeout")).scalar_one()
        await ensure_database_schema(database)
        async with engine.connect() as connection:
            assert (await connection.exec_driver_sql("SHOW lock_timeout")).scalar_one() == before
        return

    begins: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record(_conn: Connection, _cursor: object, sql: str, *_args: object) -> None:
        if sql.startswith("BEGIN"):
            begins.append(sql)

    await ensure_database_schema(database)
    await check_schema_version(database)
    assert begins == ["BEGIN IMMEDIATE", "BEGIN"]


async def test_sqlite_lock_timeout_allows_retry(tmp_path: Path) -> None:
    settings = DatabaseSettings(data_dir=tmp_path, sqlite=SQLiteSettings(timeout_seconds=0.1))
    async with asyncio.timeout(5), open_database(settings) as writer, open_database(settings) as client:
        async with writer.transaction() as session:
            connection = await session.connection()
            await connection.exec_driver_sql("CREATE TABLE draft (id INTEGER)")
            await connection.exec_driver_sql("DROP TABLE draft")
            with pytest.raises(DatabaseOperationError), patch.object(command, "upgrade") as upgrade:
                await ensure_database_schema(client)
            upgrade.assert_not_called()

        await ensure_database_schema(client)
        await check_schema_version(writer)


@pytest.mark.parametrize("case", ["multiple", "fallback", "missing", "system", "temporary"])
async def test_unsafe_postgresql_search_path_is_rejected(postgresql_engines: Engines, case: str) -> None:
    engine, observer = postgresql_engines
    async with engine.begin() as connection:
        if case == "multiple":
            # 保留合法的首个 schema，只增加第二个有效搜索目标。
            await connection.exec_driver_sql(
                "SELECT set_config('search_path', quote_ident(current_schema()) || ', pg_catalog', false)"
            )
        elif case == "fallback":
            # 不存在的首项会被静默忽略。此时只检查生效的 schema 无法识别路径污染。
            expected = (await connection.exec_driver_sql("SELECT current_schema()")).scalar_one()
            await connection.exec_driver_sql(
                "SELECT set_config('search_path', quote_ident(current_schema() || '_missing') "
                "|| ', ' || quote_ident(current_schema()), false)"
            )
            assert (await connection.exec_driver_sql("SELECT current_schemas(false)")).scalar_one() == [expected]
        elif case == "missing":
            # 只配置应用专用目标，目标缺失时不能回落到其他 schema。
            await connection.exec_driver_sql(
                "SELECT set_config('search_path', quote_ident(current_schema() || '_missing'), false)"
            )
            assert (await connection.exec_driver_sql("SELECT current_schema()")).scalar_one() is None
        elif case == "system":
            await connection.exec_driver_sql("SET search_path = pg_catalog")
        else:
            await connection.exec_driver_sql("CREATE TEMPORARY TABLE scratch (id INTEGER)")

    with patch.object(command, "upgrade") as upgrade, pytest.raises(DatabaseSchemaError, match="专用 schema"):
        await ensure_database_schema(_database(engine))
    upgrade.assert_not_called()
    assert not await _tables(observer)
