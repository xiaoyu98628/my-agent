"""配置应用数据库的 Alembic 离线和异步在线迁移环境。"""

import asyncio
from logging.config import fileConfig
from typing import Literal

from alembic import context
from alembic.autogenerate.api import AutogenContext
from sqlalchemy.engine import Connection

from app.config.settings import Settings
from app.runtime.paths import data_dir
from app.storage.connection import build_database_url
from app.storage.engine import create_database_engine
from app.storage.model_registry import load_model_metadata
from app.storage.orm.types import UTCDateTime

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
# if config.config_file_name is not None:
#     fileConfig(config.config_file_name)

# 命令行使用 alembic.ini 的日志配置，应用内调用沿用已有日志。
if config.cmd_opts is not None and config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# add your model's MetaData object here
# for 'autogenerate' support
# from myapp import mymodel
# target_metadata = mymodel.Base.metadata
target_metadata = load_model_metadata()

def load_migration_settings() -> Settings:
    """使用应用配置，缺失时停止迁移，避免意外初始化默认数据库。"""
    path = data_dir() / "config.toml"
    if not path.is_file():
        raise FileNotFoundError(f"迁移配置文件不可用：{path}")
    return Settings(config_file=path)

def render_item(kind: str, obj: object, _context: AutogenContext) -> str | Literal[False]:
    """让历史迁移只依赖 UTCDateTime 对应的数据库类型。"""
    if kind == "type" and isinstance(obj, UTCDateTime):
        return "sa.DateTime(timezone=True)"
    return False

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    """按当前数据库方言生成 SQL，不创建引擎或连接。"""
    settings = load_migration_settings()
    url = build_database_url(settings.database, data_dir=settings.config_file.parent)

    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        transactional_ddl=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """在当前连接上执行迁移，SQLite 连接由项目引擎显式开启事务。"""
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        render_as_batch=connection.dialect.name == "sqlite",
        transactional_ddl=True,
        render_item=render_item,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations(settings: Settings) -> None:
    """In this scenario we need to create an Engine
    and associate a connection with the context.

    """

    """创建本次命令专用的引擎，迁移结束后释放。"""
    engine = await asyncio.to_thread(
        create_database_engine,
        settings.database,
        data_dir=settings.config_file.parent,
    )

    try:
        async with engine.connect() as connection:
            await connection.run_sync(do_run_migrations)
    except BaseException as exc:
        try:
            await engine.dispose()
        except Exception as cleanup:
            exc.add_note(f"释放迁移引擎失败（{type(cleanup).__name__}）")
        raise
    else:
        await engine.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""

    """优先复用调用方的连接，独立命令才启动事件循环。"""
    if "connection" in config.attributes:
        connection = config.attributes["connection"]
        if not isinstance(connection, Connection):
            raise TypeError("请通过 AsyncConnection.run_sync 传入同步 Connection")
        do_run_migrations(connection)
        return

    asyncio.run(run_async_migrations(load_migration_settings()))


if context.get_x_argument(as_dictionary=False):
    raise ValueError("当前迁移环境不接受 -x 参数")

if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
