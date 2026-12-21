"""为启动迁移提供可提交的独立库或 schema，为迁移历史测试提供可回滚的连接。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.config import Config
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.schema import CreateSchema, DropSchema

from app.config.database import DatabaseSettings
from app.config.settings import Settings
from app.runtime import paths
from app.storage import migrations
from app.storage.engine import create_database_engine


async def _drop_test_schema(engine: AsyncEngine, name: str) -> None:
    async with engine.begin() as connection:
        await connection.execute(DropSchema(name, cascade=True))


@pytest.fixture
def startup_settings(tmp_path: Path, pytestconfig: pytest.Config) -> DatabaseSettings:
    path: Path | None = pytestconfig.getoption("--migration-postgresql-config")
    if path is None:
        return DatabaseSettings(data_dir=tmp_path)
    settings = Settings(config_file=path.resolve(strict=True)).database
    if settings.driver != "postgresql":
        pytest.fail("自动迁移集成测试配置必须选用 PostgreSQL")
    return settings


@pytest_asyncio.fixture
async def startup_engines(startup_settings: DatabaseSettings) -> AsyncIterator[tuple[AsyncEngine, AsyncEngine]]:
    """两个独立连接池共享一个新库或专用 schema，允许真实提交和跨连接验证。"""
    settings = startup_settings
    name = f"agent_test_{uuid4().hex}"
    async with AsyncExitStack() as stack:
        if settings.driver == "postgresql":
            # 启动预检拒绝 pg_temp。仅对单独指定的测试库创建随机 schema。
            admin = await asyncio.to_thread(create_database_engine, settings)
            stack.push_async_callback(admin.dispose)
            async with admin.begin() as connection:
                await connection.execute(CreateSchema(name))
            stack.push_async_callback(_drop_test_schema, admin, name)

            # 客户端使用被测配置入口选择随机 schema，保留管理员的原始设置。
            assert settings.postgresql is not None
            target = settings.postgresql.model_copy(update={"schema_name": name})
            settings = settings.model_copy(update={"postgresql": target})

        async def client() -> AsyncEngine:
            engine = await asyncio.to_thread(create_database_engine, settings)
            stack.push_async_callback(engine.dispose)
            if settings.driver == "postgresql":
                # 包括故障重连在内，每条连接建立时即限定搜索路径，禁止回落到 public。
                @event.listens_for(engine.sync_engine, "do_connect")
                def isolate(_dialect: object, _record: object, _args: object, params: dict[str, object]) -> None:
                    server_settings = params["server_settings"]
                    assert isinstance(server_settings, dict)
                    assert server_settings["search_path"] == name
                    params["server_settings"] = {**server_settings, "statement_timeout": "10s"}

                async with engine.connect() as connection:
                    assert (await connection.exec_driver_sql("SELECT current_schema()")).scalar_one() == name
            return engine

        yield await client(), await client()


@pytest.fixture
def postgresql_engines(startup_engines: tuple[AsyncEngine, AsyncEngine]) -> tuple[AsyncEngine, AsyncEngine]:
    if startup_engines[0].dialect.name != "postgresql":
        pytest.skip("通过 --migration-postgresql-config 指定独立的 PostgreSQL 测试库")
    return startup_engines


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
