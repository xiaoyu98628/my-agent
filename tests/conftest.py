"""为 ORM 和应用启动测试提供隔离的 SQLite 或 PostgreSQL 环境。"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import MetaData
from sqlalchemy.ext.asyncio import AsyncConnection, async_sessionmaker
from sqlalchemy.schema import CreateIndex, CreateSchema, CreateTable, DropSchema

from app.bootstrap.model_registry import load_model_metadata
from app.config.database import DatabaseSettings
from app.config.settings import Settings
from app.storage.database import Database, open_database
from app.storage.engine import create_database_engine


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--orm-postgresql-config",
        type=Path,
        help="使用指定的 PostgreSQL 测试配置运行应用 ORM 集成测试，默认使用临时 SQLite。",
    )
    parser.addoption(
        "--migration-postgresql-config",
        type=Path,
        help="使用专用 PostgreSQL 测试库验证启动迁移，会创建和清理随机 schema，默认使用临时 SQLite。",
    )


@pytest.fixture(scope="session")
def migration_postgresql_config(pytestconfig: pytest.Config) -> Path | None:
    path: Path | None = pytestconfig.getoption("--migration-postgresql-config")
    return path.resolve(strict=True) if path is not None else None


@pytest_asyncio.fixture
async def startup_settings(tmp_path: Path, migration_postgresql_config: Path | None) -> AsyncIterator[DatabaseSettings]:
    """每个用例独占可提交的临时库或随机 schema，允许跨连接、跨进程检查启动结果。"""
    if migration_postgresql_config is None:
        yield DatabaseSettings(data_dir=tmp_path)
        return

    config = await asyncio.to_thread(Settings, config_file=migration_postgresql_config)
    settings = config.database
    if settings.driver != "postgresql" or settings.postgresql is None:
        pytest.fail("自动迁移集成测试配置必须选用 PostgreSQL")

    # 管理连接始终保留原搜索路径，测试只获得指向新 schema 的配置。
    name = f"agent_test_{uuid4().hex}"
    target = settings.postgresql.model_copy(update={"schema_name": name})
    admin = await asyncio.to_thread(create_database_engine, settings)
    try:
        async with admin.begin() as connection:
            await connection.execute(CreateSchema(name))
        try:
            yield settings.model_copy(update={"postgresql": target})
        finally:
            async with admin.begin() as connection:
                await connection.execute(DropSchema(name, cascade=True))
    finally:
        await admin.dispose()


async def _create_temporary_tables(connection: AsyncConnection, metadata: MetaData) -> None:
    # 限定名称解析范围，即使漏建一张表也不能回落到已有的业务表。
    await connection.exec_driver_sql("SET LOCAL search_path = pg_temp, pg_catalog")
    await connection.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
    for table in metadata.sorted_tables:
        ddl = str(CreateTable(table).compile(dialect=connection.dialect)).strip()
        if table.schema is not None or not ddl.startswith("CREATE TABLE "):
            raise ValueError("仅支持在临时命名空间创建无显式 schema 的表")
        temporary = ddl.replace("CREATE TABLE ", "CREATE TEMPORARY TABLE ", 1)
        await connection.exec_driver_sql(f"{temporary} ON COMMIT DROP")
        # 主线程唯一性由部分唯一索引保证，单独执行 CreateTable 不会创建索引。
        for index in table.indexes:
            await connection.execute(CreateIndex(index))


@pytest.fixture(scope="session")
def _postgresql_settings(pytestconfig: pytest.Config) -> DatabaseSettings | None:
    config_path: Path | None = pytestconfig.getoption("--orm-postgresql-config")
    if config_path is None:
        return None
    settings = Settings(config_file=config_path.resolve(strict=True)).database
    if settings.driver != "postgresql":
        pytest.fail("指定的 ORM 集成测试配置必须选用 PostgreSQL")
    return settings


@pytest_asyncio.fixture
async def database(tmp_path: Path, _postgresql_settings: DatabaseSettings | None) -> AsyncIterator[Database]:
    metadata = load_model_metadata()
    if _postgresql_settings is None:
        async with open_database(DatabaseSettings(data_dir=tmp_path)) as resource:
            async with resource.transaction() as session:
                connection = await session.connection()
                await connection.run_sync(metadata.create_all)
            yield resource
        return

    engine = create_database_engine(_postgresql_settings)
    try:
        async with engine.connect() as connection:
            # 每个用例独占连接。业务提交和回滚只影响保存点，外层事务始终回滚。
            transaction = await connection.begin()
            try:
                await _create_temporary_tables(connection, metadata)
                sessions = async_sessionmaker(
                    connection,
                    join_transaction_mode="create_savepoint",
                    expire_on_commit=False,
                    autobegin=False,
                    close_resets_only=False,
                )
                yield Database(sessions)
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()
