"""启动时初始化或升级 SQLite 或 PostgreSQL 应用数据库。"""

from threading import Lock

from alembic import command
from alembic.config import Config
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError, DisconnectionError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.storage.database import Database
from app.storage.engine import SQLITE_BEGIN_IMMEDIATE
from app.storage.errors import DatabaseError, DatabaseMigrationError, DatabaseSchemaError
from app.storage.schema import (
    MigrationHistory,
    is_empty_postgresql_schema,
    is_empty_sqlite_database,
    load_migration_history,
    read_schema_version,
)

# Alembic 的环境代理由进程共享，避免不同库的升级命令在同一进程内交错。
_ALEMBIC_GUARD = Lock()


def _upgrade(connection: Connection, target: str) -> None:
    if not _ALEMBIC_GUARD.acquire(blocking=False):
        raise DatabaseMigrationError("当前进程正在执行另一个数据库迁移")

    try:
        config = Config()
        config.set_main_option("script_location", "app.storage:migrations")
        config.attributes["connection"] = connection
        command.upgrade(config, target)
    except DatabaseError, DBAPIError, DisconnectionError, PoolTimeoutError:
        # 沿用 Database.transaction() 对数据库异常的分类。
        raise
    except Exception as exc:
        raise DatabaseMigrationError("执行数据库迁移脚本失败") from exc
    finally:
        _ALEMBIC_GUARD.release()


def _prepare_postgresql(connection: Connection) -> None:
    # 持锁者提交后，下一条查询必须能看见新的迁移版本。
    connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
    connection.exec_driver_sql("SET LOCAL lock_timeout = '30s'")
    connection.exec_driver_sql("SELECT pg_catalog.pg_advisory_xact_lock(1297695051, 1)")

    # 当前 ORM 与 Alembic 都使用未限定表名，拒绝可能跨 schema 解析的配置。
    valid = connection.exec_driver_sql(
        """
        SELECT pg_catalog.cardinality(pg_catalog.current_schemas(false)) = 1
           AND pg_catalog.current_schema() !~ '^pg_'
           AND pg_catalog.current_schema() <> 'information_schema'
           AND pg_catalog.pg_my_temp_schema() = 0
        """
    ).scalar_one()

    if not valid:
        raise DatabaseSchemaError("PostgreSQL 自动迁移需要唯一、明确的应用专用 schema")


def _ensure_schema(connection: Connection, history: MigrationHistory) -> None:
    dialect = connection.dialect.name

    if dialect == "postgresql":
        _prepare_postgresql(connection)
    elif dialect != "sqlite":
        raise DatabaseMigrationError("当前数据库不支持自动迁移")

    version = read_schema_version(connection, history)

    if version.current == history.head:
        return

    if version.current is None:
        is_empty = is_empty_sqlite_database if dialect == "sqlite" else is_empty_postgresql_schema

        if not is_empty(connection):
            raise DatabaseSchemaError("目标库或 schema 已有结构对象但没有迁移版本记录，拒绝自动初始化")

    _upgrade(connection, history.head)
    read_schema_version(connection, history).require_current()


async def ensure_database_schema(database: Database) -> None:
    """在业务服务启动前准备数据库，失败时向调用方传播异常。"""
    history = await load_migration_history()

    async with database.transaction() as session:
        # 首次取得连接时指定事务模式，确保先获得 SQLite 写锁，再读取版本。
        connection = await session.connection(execution_options={SQLITE_BEGIN_IMMEDIATE: True})
        await connection.run_sync(_ensure_schema, history)
