"""为项目迁移历史和临时生成的迁移提供同一套数据库隔离。"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncConnection

from app.config.database import DatabaseSettings
from app.storage.engine import create_database_engine


@pytest_asyncio.fixture
async def migration_connection(
    tmp_path: Path, _postgresql_settings: DatabaseSettings | None
) -> AsyncIterator[AsyncConnection]:
    """每个用例独占一个空库或 PostgreSQL 临时命名空间，外层事务始终回滚。"""
    settings = _postgresql_settings or DatabaseSettings(data_dir=tmp_path / "separate")
    engine = await asyncio.to_thread(create_database_engine, settings)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                if connection.dialect.name == "postgresql":
                    # 先分配临时命名空间，禁止版本检测或回退访问同名业务表。
                    await connection.exec_driver_sql("SET LOCAL search_path = pg_temp, pg_catalog")
                    await connection.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
                    await connection.exec_driver_sql(
                        "CREATE TEMPORARY TABLE migration_guard (id INTEGER) ON COMMIT DROP"
                    )
                    result = await connection.exec_driver_sql(
                        "SELECT current_schema() = pg_my_temp_schema()::regnamespace::text"
                    )
                    assert result.scalar_one()
                yield connection
                assert transaction.is_active
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()
