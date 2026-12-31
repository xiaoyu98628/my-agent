"""配置应用数据库的 Alembic 离线和异步在线迁移环境。"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from logging.config import fileConfig
from typing import Literal

from alembic import command, context
from alembic.autogenerate.api import AutogenContext
from alembic.util import CommandError
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.schema import CheckConstraint, conv
from sqlalchemy.sql.elements import TextClause

from app.bootstrap.model_registry import load_model_metadata
from app.config.database import DatabaseSettings, PostgreSQLSettings
from app.config.settings import Settings
from app.runtime.resources import (
    open_in_thread,
    preserve_primary_error,
)
from app.storage.engine import create_database_engine
from app.storage.migration import acquire_migration_connection
from app.storage.migrations.revisions import split_by_table
from app.storage.orm.checks import DDL_DIALECT_KEY
from app.storage.orm.types import UTCDateTime
from app.storage.session import create_session_factory

config = context.config

# 命令行使用 alembic.ini 的日志配置，应用内调用沿用已有日志。
if config.cmd_opts is not None and config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = load_model_metadata()

# 为缩进、字符串引号和参数分隔符预留空间。
_SQL_CHUNK_SIZE = 96


def _render_sql_literal(sql: str) -> str:
    """优先在逻辑运算符前分段，保留原文中的空格和转义字符。"""
    parts: list[str] = []

    while len(sql) > _SQL_CHUNK_SIZE:
        window = sql[:_SQL_CHUNK_SIZE]

        offset = max(window.rfind(" AND "), window.rfind(" OR "))

        if offset < 0:
            offset = window.rfind(" ")

        end = offset + 1 if offset >= 0 else _SQL_CHUNK_SIZE

        parts.append(repr(sql[:end]))
        sql = sql[end:]

    parts.append(repr(sql))

    return "\n".join(parts)


def render_item(kind: str, obj: object, autogen_context: AutogenContext) -> str | Literal[False]:
    """渲染 UTC 时间、方言限定的表级检查约束和较长的检查表达式。"""
    if kind == "type" and isinstance(obj, UTCDateTime):
        return "sa.DateTime(timezone=True)"

    if kind != "check" or not isinstance(obj, CheckConstraint):
        return False

    dialect = obj.info.get(DDL_DIALECT_KEY)
    if DDL_DIALECT_KEY in obj.info and dialect not in ("sqlite", "postgresql"):
        raise CommandError(f"检查约束 {obj.name} 的 DDL 方言无效")

    if (
        not isinstance(obj.sqltext, TextClause)
        or not isinstance(obj.name, conv)
        or obj.dialect_kwargs
        or obj.deferrable is not None
        or obj.initially is not None
        or obj.comment is not None
    ):
        if dialect is not None:
            raise CommandError(f"无法安全渲染带方言条件的检查约束 {obj.name}")
        return False

    sql = autogen_context.migration_context.impl.render_ddl_sql_expr(obj.sqltext)
    if dialect is None and len(sql) <= _SQL_CHUNK_SIZE:
        return False

    literal = _render_sql_literal(sql)
    rendered = f"sa.CheckConstraint({literal}, name=op.f({obj.name!r}))"

    if dialect is not None:
        rendered += f".ddl_if(dialect={dialect!r})"

    return rendered


def run_migrations_offline() -> None:
    """生成与应用目标一致的离线 SQL，不创建数据库连接。"""
    database = Settings().database
    selected = database.selected

    context.configure(
        url=database.url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        transactional_ddl=True,
    )

    with context.begin_transaction():
        if isinstance(selected, PostgreSQLSettings):
            # 离线脚本不经过连接池。只写入已校验的单个标识符，执行时再次核对。
            name = selected.schema_name
            context.execute(f'SET LOCAL search_path TO "{name}"')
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
        process_revision_directives=split_by_table if getattr(config.cmd_opts, "autogenerate", False) else None,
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


@asynccontextmanager
async def _migration_engine(
    engine: AsyncEngine,
) -> AsyncGenerator[AsyncEngine]:
    """释放独立迁移命令创建的数据库引擎。"""
    try:
        yield engine
    finally:
        await engine.dispose()


async def run_async_migrations(
    database: DatabaseSettings,
) -> None:
    """创建迁移专用引擎，在事务结束后释放全部资源。"""
    async with open_in_thread(
        lambda: create_database_engine(database),
        lambda engine: engine.dispose(),
        manage=lambda engine: preserve_primary_error(
            _migration_engine(engine),
            name="迁移引擎",
        ),
        name="database_engine",
    ) as engine:
        sessions = create_session_factory(engine)

        async with (
            preserve_primary_error(
                sessions(),
                name="数据库会话",
            ) as session,
            preserve_primary_error(
                session.begin(),
                name="数据库事务",
            ),
        ):
            if _requires_migration_lock():
                connection = await acquire_migration_connection(session)
            else:
                connection = await session.connection()

            await connection.run_sync(do_run_migrations)


def run_migrations_online() -> None:
    """注入连接的调用方负责事务和锁，独立命令自行读取配置。"""
    if "connection" in config.attributes:
        connection = config.attributes["connection"]

        if not isinstance(connection, Connection):
            raise TypeError("请通过 AsyncConnection.run_sync 传入同步 Connection")

        do_run_migrations(connection)
        return

    asyncio.run(run_async_migrations(Settings().database))


if context.get_x_argument(as_dictionary=False):
    raise CommandError("当前迁移环境不接受 -x 参数")

if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
