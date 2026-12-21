"""为项目迁移历史和临时生成的迁移提供同一套数据库隔离。"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from alembic.config import Config
from sqlalchemy.ext.asyncio import AsyncConnection

from app.config.database import DatabaseSettings
from app.runtime import paths
from app.storage import migrations
from app.storage.engine import create_database_engine


@pytest.fixture
def project_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    # 只读取项目的配置和版本文件，所有数据库路径均指向本次测试目录。
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path / "state")
    ini = Path(migrations.__file__).resolve().parents[1] / "alembic.ini"
    return Config(str(ini))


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
