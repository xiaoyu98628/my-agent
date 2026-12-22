"""配置应用数据库的 Alembic 离线和异步在线迁移环境。"""

import asyncio
from collections.abc import Generator
from contextlib import contextmanager
from logging.config import fileConfig
from typing import Literal

from alembic import command, context
from alembic.autogenerate.api import AutogenContext
from alembic.util import CommandError
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from app.config.database import DatabaseSettings, PostgreSQLSettings
from app.config.settings import Settings
from app.errors.base import AppError
from app.storage.engine import DRIVER_ERRORS, create_database_engine
from app.storage.migration import acquire_migration_connection
from app.storage.migrations.revisions import split_by_table
from app.storage.model_registry import load_model_metadata
from app.storage.orm.types import UTCDateTime
from app.storage.session import (
    create_session_factory,
    preserve_primary_error,
)

config = context.config

# 命令行使用 alembic.ini 的日志配置，应用内调用沿用已有日志。
if config.cmd_opts is not None and config.config_file_name is not None:
    fileConfig(
        config.config_file_name,
        disable_existing_loggers=False,
    )

target_metadata = load_model_metadata()


def render_item(
    kind: str,
    obj: object,
    _context: AutogenContext,
) -> str | Literal[False]:
    """让历史迁移只依赖 UTCDateTime 对应的数据库类型。"""
    if kind == "type" and isinstance(obj, UTCDateTime):
        return "sa.DateTime(timezone=True)"

    return False


@contextmanager
def _cli_errors(message: str) -> Generator[None]:
    # 仅保护独立命令的配置和连接操作，保留程序化调用的异常链。
    if config.cmd_opts is None:
        yield
        return

    try:
        yield

    except AppError as exc:
        raise CommandError(exc.message) from None

    except (*DRIVER_ERRORS, ValueError, SQLAlchemyError):
        raise CommandError(message) from None


def _database_settings() -> DatabaseSettings:
    with _cli_errors("无法加载数据库配置，请检查 config.toml"):
        return Settings().database


def run_migrations_offline() -> None:
    """生成与应用目标一致的离线 SQL，不创建数据库连接。"""
    database = _database_settings()
    selected = database.selected

    with _cli_errors("无法解析数据库地址，请检查数据库配置"):
        url = database.url

    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        transactional_ddl=True,
    )

    with context.begin_transaction():
        if isinstance(selected, PostgreSQLSettings):
            # 离线脚本不经过连接池。
            # 只写入已校验的单个标识符，执行时再次核对。
            name = selected.schema_name

            context.execute(
                f'SET LOCAL search_path TO "{name}"',
            )

            context.execute(
                f"""
                DO $guard$
                BEGIN
                    IF pg_catalog.current_schema()::text IS DISTINCT FROM '{name}'
                       OR pg_catalog.pg_my_temp_schema() <> 0 THEN
                        RAISE EXCEPTION 'PostgreSQL schema unavailable or unsafe';
                    END IF;
                END;
                $guard$
                """
            )

        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """在当前连接上执行迁移，并为自动生成命令注册按表拆分规则。"""
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        render_as_batch=connection.dialect.name == "sqlite",
        transactional_ddl=True,
        render_item=render_item,
        process_revision_directives=(split_by_table if getattr(config.cmd_opts, "autogenerate", False) else None),
    )

    with context.begin_transaction():
        context.run_migrations()


def _requires_migration_lock() -> bool:
    # current 只查询版本，edit current 可能等待编辑器退出。
    # 其余在线命令默认加锁，包括可能在空库建版本表的 check 和自动生成。
    match getattr(config.cmd_opts, "cmd", None):
        case (command.current | command.edit, *_):
            return False

        case _:
            return True


async def run_async_migrations(
    database: DatabaseSettings,
) -> None:
    """创建本次命令专用的引擎，迁移结束后释放。"""
    with _cli_errors("无法创建数据库引擎，请检查路径、权限和驱动"):
        engine = await asyncio.to_thread(
            create_database_engine,
            database,
        )

    try:
        sessions = create_session_factory(engine)

        async with (
            preserve_primary_error(sessions()) as session,
            preserve_primary_error(session.begin()),
        ):
            with _cli_errors(
                "无法连接数据库或取得迁移锁，请检查连接配置和数据库状态",
            ):
                if _requires_migration_lock():
                    connection = await acquire_migration_connection(
                        session,
                    )
                else:
                    connection = await session.connection()

            await connection.run_sync(do_run_migrations)

    except BaseException as exc:
        try:
            await engine.dispose()

        except Exception as cleanup:
            exc.add_note(
                f"释放迁移引擎失败（{type(cleanup).__name__}）",
            )

        raise

    else:
        with _cli_errors("释放数据库连接池失败"):
            await engine.dispose()


def run_migrations_online() -> None:
    """注入连接的调用方负责事务和锁，独立命令自行读取配置。"""
    if "connection" in config.attributes:
        connection = config.attributes["connection"]

        if not isinstance(connection, Connection):
            raise TypeError(
                "请通过 AsyncConnection.run_sync 传入同步 Connection",
            )

        do_run_migrations(connection)
        return

    asyncio.run(
        run_async_migrations(_database_settings()),
    )


if context.get_x_argument(as_dictionary=False):
    raise CommandError("当前迁移环境不接受 -x 参数")

if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
