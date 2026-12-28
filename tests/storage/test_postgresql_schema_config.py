"""验证 PostgreSQL 配置、离线 SQL 和连接池复用时的目标隔离。"""

import asyncio
from io import StringIO
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from asyncpg.connection import Connection as PostgreSQLConnection
from asyncpg.exceptions import RaiseError
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.bootstrap.model_registry import load_model_metadata
from app.config.database import DatabaseSettings, PostgreSQLSettings
from app.runtime import paths
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseSchemaError
from app.storage.migration import ensure_database_schema
from app.storage.session import create_session_factory
from tests.storage.schema_checks import check_schema_version


@pytest.mark.parametrize(
    "name",
    ["", "a" * 64, "other,public", "pg_temp", "pg_catalog", "information_schema", "$user", "a.b", "a\n", "x'", "A"],
)
def test_reject_invalid_schema(name: str) -> None:
    with pytest.raises(ValidationError):
        PostgreSQLSettings(username="demo", database="test_db", schema_name=name)


@pytest.mark.parametrize("name", ["public", "my_agent", "_tenant2", "x" * 63])
def test_accept_single_schema_name(name: str) -> None:
    settings = PostgreSQLSettings(username="demo", database="test_db", schema_name=name)
    assert settings.schema_name == name


def _offline_sql(project_config: Config, name: str) -> str:
    path = paths.default_config_file()
    path.parent.mkdir(parents=True)
    path.write_text(
        '[database]\ndriver = "postgresql"\n[database.postgresql]\n'
        f'username = "demo"\ndatabase = "test_db"\nschema_name = "{name}"\n',
        encoding="utf-8",
    )
    output = StringIO()
    project_config.output_buffer = output
    command.upgrade(project_config, "head", sql=True)
    return output.getvalue()


def test_offline_script_selects_target_inside_transaction(project_config: Config) -> None:
    sql = _offline_sql(project_config, "tenant_one")
    assert sql.index("BEGIN;") < sql.index('SET LOCAL search_path TO "tenant_one"') < sql.index("CREATE TABLE")
    assert sql.index("pg_catalog.current_schema()") < sql.index("CREATE TABLE")
    assert sql.rstrip().endswith("COMMIT;")


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [False, True], ids=["available", "missing"])
async def test_execute_offline_sql_in_isolated_schema(
    postgresql_engines: tuple[AsyncEngine, AsyncEngine], project_config: Config, missing: bool
) -> None:
    first, second = postgresql_engines
    async with first.connect() as connection:
        # 离线脚本自带 BEGIN 和 COMMIT，交给驱动整段执行，避免外层事务影响结果。
        driver = (await connection.get_raw_connection()).driver_connection
        assert isinstance(driver, PostgreSQLConnection)
        target = await driver.fetchval("SELECT current_schema()")
        assert isinstance(target, str) and target.startswith("agent_test_")
        name = f"{target}_missing" if missing else target
        sql = await asyncio.to_thread(_offline_sql, project_config, name)
        # 清空默认路径，确保成功时是脚本自己选择了正确的 schema。
        await driver.execute("SET search_path TO ''")
        try:
            before = await driver.fetchval("SHOW search_path")
            assert await driver.fetchval("SELECT current_schema()") is None
            if missing:
                with pytest.raises(RaiseError, match="schema unavailable"):
                    await driver.execute(sql)
                await driver.execute("ROLLBACK")
            else:
                await driver.execute(sql)
            assert not driver.is_in_transaction()
            assert await driver.fetchval("SHOW search_path") == before
            assert await driver.fetchval("SELECT current_schema()") is None
        finally:
            if driver.is_in_transaction():
                await driver.execute("ROLLBACK")
            await driver.execute("RESET search_path")

    if missing:
        async with second.connect() as observer:
            assert (await observer.exec_driver_sql("SELECT to_regclass('alembic_version')")).scalar_one() is None
    else:
        await check_schema_version(Database(create_session_factory(second)))


@pytest.mark.asyncio
async def test_missing_target_never_falls_back(startup_settings: DatabaseSettings) -> None:
    if startup_settings.postgresql is None:
        pytest.skip("需要专用 PostgreSQL 测试库")
    target = startup_settings.postgresql.model_copy(update={"schema_name": f"missing_{uuid4().hex}"})
    settings = startup_settings.model_copy(update={"postgresql": target})
    with pytest.raises(DatabaseSchemaError, match="专用 schema"):
        async with open_database(settings):
            pytest.fail("目标不存在时不能交出数据库")


@pytest.mark.asyncio
async def test_pool_rejects_switch_to_another_valid_schema(
    postgresql_engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    first, second = postgresql_engines
    database = Database(create_session_factory(first))
    await ensure_database_schema(database, metadata=load_model_metadata())
    async with first.begin() as connection:
        original = (await connection.exec_driver_sql("SELECT current_schema()")).scalar_one()
        assert original != "public"
        await connection.exec_driver_sql("SET search_path TO public")

    with pytest.raises(DatabaseSchemaError, match="专用 schema"):
        await check_schema_version(database)

    # 池中污染的连接应失效。后续新连接应仍使用原来的 schema。
    await check_schema_version(database)
    async with second.connect() as other:
        assert (await other.exec_driver_sql("SELECT current_schema()")).scalar_one() == original
