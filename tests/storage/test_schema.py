"""验证迁移历史、版本读取与严格预检，以及 SQLite 和 PostgreSQL 的初始化条件。"""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, async_sessionmaker

from app.config.database import DatabaseSettings
from app.storage import schema
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseOperationError, DatabaseSchemaError, DatabaseSetupError
from app.storage.schema import (
    SchemaVersion,
    has_only_empty_version_table,
    is_empty_postgresql_schema,
    is_empty_sqlite_database,
    load_migration_history,
    read_schema_version,
)
from tests.storage.schema_checks import check_schema_version

pytestmark = pytest.mark.asyncio


@pytest.fixture
def schema_database(migration_connection: AsyncConnection) -> Database:
    # 预检和迁移共用隔离连接，预检的提交或回滚只影响自己的保存点。
    sessions = async_sessionmaker(migration_connection, autobegin=False, join_transaction_mode="create_savepoint")
    return Database(sessions)


def _upgrade(connection: Connection, config: Config, target: str) -> None:
    config.attributes["connection"] = connection
    command.upgrade(config, target)


@pytest.mark.parametrize("case", ["merge", "depends_on"])
async def test_single_head_with_non_linear_history_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # 使用真实脚本让 Alembic 解析 down_revision 和 depends_on。
    monkeypatch.setattr(schema, "__file__", str(tmp_path / "schema.py"))
    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True)

    def write(revision: str, parent: str | tuple[str, str] | None, dependency: str | None = None) -> None:
        (versions / f"{revision}.py").write_text(
            f"revision = {revision!r}\ndown_revision = {parent!r}\ndepends_on = {dependency!r}\n",
            encoding="utf-8",
        )

    write("first", None)
    write("second", "first")
    if case == "merge":
        write("parallel", "first")
        write("merged", ("second", "parallel"))
    else:
        write("third", "second", dependency="first")

    assert len(ScriptDirectory(versions.parent).get_heads()) == 1
    with pytest.raises(DatabaseSetupError, match="线性版本链"):
        await load_migration_history()


async def test_history_matches_every_revision_visible_in_the_same_transaction(
    migration_connection: AsyncConnection, project_config: Config
) -> None:
    history = await load_migration_history()
    directory = ScriptDirectory.from_config(project_config)
    revisions = [script.revision for script in directory.walk_revisions()]
    assert history.head == revisions[0]
    assert history.ancestors == frozenset(revisions[1:])

    # 逐步升级后在原连接复查，读取版本不得提前提交调用方的事务。
    savepoint = await migration_connection.begin_nested()
    try:
        for revision in reversed(revisions):
            await migration_connection.run_sync(_upgrade, project_config, revision)
            version = await migration_connection.run_sync(read_schema_version, history)
            assert version == SchemaVersion(current=revision, expected=history.head)
            if revision == history.head:
                version.require_current()
            else:
                with pytest.raises(DatabaseSchemaError, match="版本与应用不匹配"):
                    version.require_current()
    finally:
        await savepoint.rollback()

    assert not await migration_connection.run_sync(lambda conn: inspect(conn).has_table("alembic_version"))


@pytest.mark.parametrize("value", ["head", "base", "", "unrecognized", "prefix"])
async def test_read_rejects_non_exact_revision_ids(migration_connection: AsyncConnection, value: str) -> None:
    history = await load_migration_history()
    revision = history.head[:-1] if value == "prefix" else value
    await migration_connection.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32))")
    await migration_connection.execute(text("INSERT INTO alembic_version VALUES (:revision)"), {"revision": revision})

    # 读取阶段必须直接拒绝未知版本，避免调用方把它当作可升级的旧版本。
    with pytest.raises(DatabaseSchemaError, match="不在应用迁移历史中"):
        await migration_connection.run_sync(read_schema_version, history)


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE business_data (id INTEGER)",
        "CREATE VIEW business_view AS SELECT 1",
        "CREATE TABLE alembic_version (version_num VARCHAR(32))",
    ],
    ids=["business-table", "view-only", "empty-version-table"],
)
async def test_unversioned_sqlite_is_not_necessarily_empty(tmp_path: Path, statement: str) -> None:
    history = await load_migration_history()
    missing = SchemaVersion(current=None, expected=history.head)
    async with open_database(DatabaseSettings(data_dir=tmp_path)) as database, database.transaction() as session:
        connection = await session.connection()
        assert await connection.run_sync(read_schema_version, history) == missing
        assert await connection.run_sync(is_empty_sqlite_database)

        await connection.exec_driver_sql(statement)
        assert await connection.run_sync(read_schema_version, history) == missing
        assert not await connection.run_sync(is_empty_sqlite_database)


async def test_empty_sqlite_ignores_temporary_and_internal_objects(tmp_path: Path) -> None:
    async with open_database(DatabaseSettings(data_dir=tmp_path)) as database, database.transaction() as session:
        connection = await session.connection()
        await connection.exec_driver_sql("CREATE TEMPORARY TABLE scratch (id INTEGER)")
        # 删除自增表后，主库仍保留 SQLite 自己维护的 sqlite_sequence。
        await connection.exec_driver_sql("CREATE TABLE discarded (id INTEGER PRIMARY KEY AUTOINCREMENT)")
        await connection.exec_driver_sql("DROP TABLE discarded")
        assert await connection.run_sync(is_empty_sqlite_database)


async def test_only_empty_version_table_distinguishes_missing_empty_and_populated(
    startup_engines: tuple[AsyncEngine, AsyncEngine], project_config: Config
) -> None:
    def verify(connection: Connection) -> None:
        project_config.attributes["connection"] = connection
        assert not has_only_empty_version_table(connection)
        command.ensure_version(project_config)
        assert has_only_empty_version_table(connection)
        connection.exec_driver_sql("INSERT INTO alembic_version (version_num) VALUES ('unknown')")
        assert not has_only_empty_version_table(connection)

    engine, _ = startup_engines
    async with engine.connect() as connection:
        await connection.run_sync(verify)


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE SEQUENCE business_sequence",
        "CREATE TYPE business_state AS ENUM ('ready')",
        "ALTER TABLE alembic_version ENABLE ROW LEVEL SECURITY",
    ],
    ids=["sequence", "type", "row-security"],
)
async def test_postgresql_version_table_exception_rejects_other_dependencies_or_row_security(
    postgresql_engines: tuple[AsyncEngine, AsyncEngine], project_config: Config, statement: str
) -> None:
    def verify(connection: Connection) -> None:
        project_config.attributes["connection"] = connection
        command.ensure_version(project_config)
        assert has_only_empty_version_table(connection)
        connection.exec_driver_sql(statement)
        assert not has_only_empty_version_table(connection)

    engine, _ = postgresql_engines
    async with engine.connect() as connection:
        await connection.run_sync(verify)


async def test_non_sqlite_never_runs_sqlite_catalog_query() -> None:
    connection = Mock(spec=Connection)
    connection.dialect = Mock(name="dialect")
    connection.dialect.name = "postgresql"
    assert is_empty_sqlite_database(connection) is False
    connection.exec_driver_sql.assert_not_called()


async def test_sqlite_never_runs_postgresql_catalog_query(tmp_path: Path) -> None:
    async with open_database(DatabaseSettings(data_dir=tmp_path)) as database, database.transaction() as session:
        connection = await session.connection()
        assert not await connection.run_sync(is_empty_postgresql_schema)


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE business_data (id INTEGER)",
        "CREATE VIEW business_view AS SELECT 1",
        "CREATE TABLE alembic_version (version_num VARCHAR(32))",
        "CREATE SEQUENCE business_sequence",
        "CREATE TYPE business_state AS ENUM ('ready')",
    ],
    ids=["table", "view", "empty-version-table", "sequence", "type"],
)
async def test_postgresql_empty_schema_excludes_existing_objects(
    postgresql_engines: tuple[AsyncEngine, AsyncEngine], statement: str
) -> None:
    engine, _ = postgresql_engines
    async with engine.connect() as connection:
        assert await connection.run_sync(is_empty_postgresql_schema)
        await connection.exec_driver_sql(statement)
        assert not await connection.run_sync(is_empty_postgresql_schema)
        await connection.rollback()
        assert await connection.run_sync(is_empty_postgresql_schema)


async def test_missing_postgresql_schema_is_not_empty(postgresql_engines: tuple[AsyncEngine, AsyncEngine]) -> None:
    engine, _ = postgresql_engines
    async with engine.connect() as connection:
        # 即使没有匹配到任何 schema，也不能将其视为可初始化的空目标。
        await connection.exec_driver_sql("SET LOCAL search_path = ''")
        assert not await connection.run_sync(is_empty_postgresql_schema)


async def test_missing_version_table_is_not_created(
    schema_database: Database, migration_connection: AsyncConnection
) -> None:
    with pytest.raises(DatabaseSchemaError, match="没有迁移版本记录"):
        await check_schema_version(schema_database)

    assert not await migration_connection.run_sync(lambda conn: inspect(conn).has_table("alembic_version"))


async def test_only_explicit_upgrade_makes_old_database_ready(
    schema_database: Database, migration_connection: AsyncConnection, project_config: Config
) -> None:
    await migration_connection.run_sync(_upgrade, project_config, "+1")
    query = "SELECT version_num FROM alembic_version"
    previous = (await migration_connection.exec_driver_sql(query)).scalar_one()

    with pytest.raises(DatabaseSchemaError, match="版本与应用不匹配"):
        await check_schema_version(schema_database)
    assert (await migration_connection.exec_driver_sql(query)).scalar_one() == previous

    await migration_connection.run_sync(_upgrade, project_config, "head")
    await check_schema_version(schema_database)
    assert (await migration_connection.exec_driver_sql(query)).scalar_one() != previous


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("DELETE FROM alembic_version", "没有迁移版本记录"),
        ("INSERT INTO alembic_version (version_num) VALUES ('extra_head')", "多个迁移版本"),
        ("UPDATE alembic_version SET version_num = 'unknown_revision'", "版本与应用不匹配"),
    ],
)
async def test_invalid_version_records_are_not_repaired(
    schema_database: Database,
    migration_connection: AsyncConnection,
    project_config: Config,
    statement: str,
    message: str,
) -> None:
    await migration_connection.run_sync(_upgrade, project_config, "head")
    await migration_connection.exec_driver_sql(statement)
    query = "SELECT version_num FROM alembic_version ORDER BY version_num"
    before = (await migration_connection.exec_driver_sql(query)).scalars().all()

    with pytest.raises(DatabaseSchemaError, match=message):
        await check_schema_version(schema_database)
    assert (await migration_connection.exec_driver_sql(query)).scalars().all() == before


async def test_broken_version_table_preserves_database_error(
    schema_database: Database, migration_connection: AsyncConnection
) -> None:
    await migration_connection.exec_driver_sql("CREATE TABLE alembic_version (wrong_column INTEGER)")
    with pytest.raises(DatabaseOperationError):
        await check_schema_version(schema_database)
    assert (await migration_connection.exec_driver_sql("SELECT 1")).scalar_one() == 1


@pytest.mark.parametrize(("heads", "message"), [([], "缺少迁移版本"), (["a", "b"], "多个迁移头")])
async def test_invalid_application_heads_fail_before_transaction(
    schema_database: Database, heads: list[str], message: str
) -> None:
    with (
        patch.object(ScriptDirectory, "get_heads", return_value=heads),
        patch.object(Database, "transaction") as transaction,
        pytest.raises(DatabaseSetupError, match=message),
    ):
        await check_schema_version(schema_database)
    transaction.assert_not_called()


async def test_script_loading_error_keeps_cause(schema_database: Database) -> None:
    original = ImportError("private-script-marker")
    with (
        patch.object(ScriptDirectory, "get_heads", side_effect=original),
        pytest.raises(DatabaseSetupError) as failure,
    ):
        await check_schema_version(schema_database)
    assert failure.value.__cause__ is original
    assert "private-script-marker" not in str(failure.value)
