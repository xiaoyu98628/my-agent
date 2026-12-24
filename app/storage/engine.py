"""构建应用异步数据库引擎，调用方负责释放连接池。"""

import logging
import sqlite3
from pathlib import Path

from asyncpg.connection import Connection as PostgreSQLConnection
from asyncpg.exceptions import InterfaceError, InternalClientError, PostgresError
from sqlalchemy import event
from sqlalchemy.engine import Connection
from sqlalchemy.engine.interfaces import AdaptedConnection, DBAPIConnection
from sqlalchemy.exc import EmulatedDBAPIException
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool.base import ConnectionPoolEntry, PoolProxiedConnection

from app.config.database import DatabaseSettings, PostgreSQLSettings, SQLiteSettings
from app.storage.codes import DatabaseCode
from app.storage.errors import (
    DatabaseConnectionError,
    DatabaseSchemaError,
    DatabaseSetupError,
)

SQLITE_BEGIN_IMMEDIATE = "my_agent_sqlite_begin_immediate"

# 仅在明确调用驱动的范围内捕获，禁止包围事务中的业务代码。
DRIVER_ERRORS = (
    OSError,
    sqlite3.Error,
    InterfaceError,
    InternalClientError,
    PostgresError,
    EmulatedDBAPIException,
)

_POOL_LOG_NAME = "my_agent"
_logger = logging.getLogger(__name__)


def _route_pool_log(record: logging.LogRecord) -> bool:
    # 池可能只记录驱动错误而不抛出。转发固定诊断，丢弃原文、参数和回溯。
    if record.levelno >= logging.WARNING:
        _logger.log(
            record.levelno,
            DatabaseCode.POOL_ERROR.code,
            extra={"diagnostic": DatabaseCode.POOL_ERROR},
        )

    return False


def _protect_pool_logs(engine: AsyncEngine) -> None:
    # 仅过滤项目命名的池，不修改其他引擎、根日志或宿主的处理器。
    pool = type(engine.pool)
    name = f"{pool.__module__}.{pool.__name__}.{_POOL_LOG_NAME}"

    logging.getLogger(name).addFilter(_route_pool_log)


def _configure_sqlite(
    connection: DBAPIConnection,
    _entry: ConnectionPoolEntry,
) -> None:
    # 外键约束是连接级设置，必须在事务开始前为每个新连接启用。
    cursor = connection.cursor()

    try:
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.execute("PRAGMA foreign_keys")

        row = cursor.fetchone()

        if row is None or row[0] != 1:
            raise DatabaseConnectionError(
                DatabaseCode.FOREIGN_KEYS_DISABLED,
            )

    except BaseException as exc:
        try:
            cursor.close()
        except Exception as cleanup:
            exc.add_note(
                f"关闭 SQLite 游标失败（{type(cleanup).__name__}）",
            )

        raise

    else:
        cursor.close()


def _begin_sqlite(connection: Connection) -> None:
    # 仅需要在读取前取得写锁的事务使用 IMMEDIATE。
    immediate = connection.get_execution_options().get(SQLITE_BEGIN_IMMEDIATE) is True

    connection.exec_driver_sql(
        "BEGIN IMMEDIATE" if immediate else "BEGIN",
    )


def _configure_postgresql(
    engine: AsyncEngine,
    settings: PostgreSQLSettings,
) -> None:
    expected = settings.schema_name

    async def matches(driver: PostgreSQLConnection) -> bool:
        # 同时核对配置文本与实际解析结果，防止缺失、无 USAGE 权限或连接池状态污染。
        valid = await driver.fetchval(
            """
            SELECT pg_catalog.current_setting('search_path') = $1::text
               AND pg_catalog.current_schema()::text = $1::text
               AND pg_catalog.pg_my_temp_schema() = 0
            """,
            expected,
            timeout=settings.connect_timeout_seconds,
        )

        return valid is True

    @event.listens_for(engine.sync_engine, "checkout")
    def check_schema(
        connection: AdaptedConnection,
        _entry: ConnectionPoolEntry,
        _proxy: PoolProxiedConnection,
    ) -> None:
        try:
            valid = connection.run_async(matches)

        except DRIVER_ERRORS as exc:
            raise DatabaseConnectionError(
                DatabaseCode.SCHEMA_CHECK_FAILED,
            ) from exc

        if not valid:
            raise DatabaseSchemaError(
                DatabaseCode.SCHEMA_UNAVAILABLE,
            )


def create_database_engine(
    database: DatabaseSettings,
) -> AsyncEngine:
    """准备 SQLite 父目录并创建引擎，首次获取连接时才访问数据库。"""
    url = database.url
    selected = database.selected

    if isinstance(selected, SQLiteSettings):
        if not url.database:
            raise DatabaseSetupError(
                DatabaseCode.SQLITE_PATH_MISSING,
            )

        Path(url.database).parent.mkdir(
            mode=0o700,
            parents=True,
            exist_ok=True,
        )

        engine = create_async_engine(
            url,
            hide_parameters=True,
            pool_logging_name=_POOL_LOG_NAME,
            pool_size=1,
            max_overflow=0,
            connect_args={
                "timeout": selected.timeout_seconds,
                # 关闭驱动的隐式 BEGIN，由 SQLAlchemy 的 begin 事件统一发起事务。
                "autocommit": sqlite3.LEGACY_TRANSACTION_CONTROL,
                "isolation_level": None,
            },
        )

        _protect_pool_logs(engine)

        event.listen(
            engine.sync_engine,
            "connect",
            _configure_sqlite,
        )

        event.listen(
            engine.sync_engine,
            "begin",
            _begin_sqlite,
        )

        return engine

    engine = create_async_engine(
        url,
        hide_parameters=True,
        pool_logging_name=_POOL_LOG_NAME,
        pool_size=selected.pool_size,
        max_overflow=selected.max_overflow,
        pool_pre_ping=selected.pool_pre_ping,
        connect_args={
            "timeout": selected.connect_timeout_seconds,
            "server_settings": {
                "search_path": selected.schema_name,
            },
        },
    )

    _protect_pool_logs(engine)
    _configure_postgresql(engine, selected)

    return engine
