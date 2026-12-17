"""构建应用异步数据库引擎，调用方负责释放连接池。"""

import sqlite3
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.engine import Connection
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import ConnectionPoolEntry

from app.config.database import DatabaseSettings, SQLiteSettings
from app.storage.connection import build_database_url
from app.storage.errors import DatabaseConnectionError


def _configure_sqlite(connection: DBAPIConnection, _entry: ConnectionPoolEntry) -> None:
    # 外键约束是连接级设置，必须在事务开始前为每个新连接启用。
    cursor = connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.execute("PRAGMA foreign_keys")
        row = cursor.fetchone()
        if row is None or row[0] != 1:
            raise DatabaseConnectionError("SQLite 外键约束未启用")
    finally:
        cursor.close()


def _begin_sqlite(connection: Connection) -> None:
    connection.exec_driver_sql("BEGIN")


def create_database_engine(database: DatabaseSettings, *, data_dir: Path) -> AsyncEngine:
    """准备 SQLite 父目录并创建引擎，首次获取连接时才访问数据库。"""
    url = build_database_url(database, data_dir=data_dir)
    selected = database.selected

    if isinstance(selected, SQLiteSettings):
        if not url.database:
            raise ValueError("缺少 SQLite 文件路径")

        Path(url.database).parent.mkdir(parents=True, exist_ok=True)

        engine = create_async_engine(
            url,
            hide_parameters=True,
            pool_size=1,
            max_overflow=0,
            connect_args={
                "timeout": selected.timeout_seconds,
                # 关闭驱动的隐式 BEGIN，由 SQLAlchemy 的 begin 事件统一发起事务。
                "autocommit": sqlite3.LEGACY_TRANSACTION_CONTROL,
                "isolation_level": None,
            },
        )

        event.listen(engine.sync_engine, "connect", _configure_sqlite)
        event.listen(engine.sync_engine, "begin", _begin_sqlite)
        return engine

    return create_async_engine(
        url,
        hide_parameters=True,
        pool_size=selected.pool_size,
        max_overflow=selected.max_overflow,
        pool_pre_ping=selected.pool_pre_ping,
        connect_args={"timeout": selected.connect_timeout_seconds},
    )
