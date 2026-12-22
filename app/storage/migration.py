"""统一在线迁移的数据库锁，并在应用启动时检查和升级数据库。"""

from threading import Lock

from alembic import command
from alembic.config import Config
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError, DisconnectionError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.storage.codes import DatabaseCode
from app.storage.database import Database
from app.storage.engine import SQLITE_BEGIN_IMMEDIATE
from app.storage.errors import (
    DatabaseError,
    DatabaseMigrationError,
    DatabaseSchemaError,
)
from app.storage.schema import (
    MigrationHistory,
    has_only_empty_version_table,
    is_empty_postgresql_schema,
    is_empty_sqlite_database,
    load_migration_history,
    read_schema_version,
)

# Alembic 的环境代理由进程共享，避免不同库的升级命令在同一进程内交错。
_ALEMBIC_GUARD = Lock()


def _prepare_postgresql(connection: Connection) -> None:
    # 等待锁的语句结束后，下一条查询必须能看见持锁者刚提交的版本。
    connection.exec_driver_sql(
        "SET TRANSACTION ISOLATION LEVEL READ COMMITTED",
    )

    connection.exec_driver_sql(
        "SET LOCAL lock_timeout = '30s'",
    )

    connection.exec_driver_sql(
        "SELECT pg_catalog.pg_advisory_xact_lock(1297695051, 1)",
    )

    # 迁移使用未限定表名，拒绝可能跨 schema 解析的配置。
    valid = connection.exec_driver_sql(
        """
        SELECT pg_catalog.cardinality(pg_catalog.current_schemas(false)) = 1
           AND pg_catalog.current_schema() !~ '^pg_'
           AND pg_catalog.current_schema() <> 'information_schema'
           AND pg_catalog.pg_my_temp_schema() = 0
        """
    ).scalar_one()

    if not valid:
        raise DatabaseSchemaError(
            DatabaseCode.UNSAFE_SCHEMA,
        )


async def acquire_migration_connection(
    session: AsyncSession,
) -> AsyncConnection:
    """在新事务的业务查询之前获得迁移锁，由调用方提交或回滚事务。"""
    dialect = session.get_bind().dialect.name

    if dialect == "sqlite":
        # 必须在首次取连接时指定，才能触发 BEGIN IMMEDIATE。
        return await session.connection(
            execution_options={
                SQLITE_BEGIN_IMMEDIATE: True,
            },
        )

    if dialect != "postgresql":
        raise DatabaseMigrationError(
            DatabaseCode.UNSUPPORTED_DIALECT,
        )

    connection = await session.connection()

    await connection.run_sync(_prepare_postgresql)

    return connection


def _upgrade(connection: Connection, target: str) -> None:
    if not _ALEMBIC_GUARD.acquire(blocking=False):
        raise DatabaseMigrationError(
            DatabaseCode.MIGRATION_BUSY,
        )

    try:
        config = Config()

        config.set_main_option(
            "script_location",
            "app.storage:migrations",
        )

        config.attributes["connection"] = connection

        command.upgrade(config, target)

    except (
        MemoryError,
        DatabaseError,
        DBAPIError,
        DisconnectionError,
        PoolTimeoutError,
    ):
        # 沿用 Database.transaction() 对数据库异常的分类。
        raise

    except Exception as exc:
        raise DatabaseMigrationError(
            DatabaseCode.MIGRATION_FAILED,
        ) from exc

    finally:
        _ALEMBIC_GUARD.release()


def _ensure_schema(
    connection: Connection,
    history: MigrationHistory,
) -> None:
    version = read_schema_version(
        connection,
        history,
    )

    if version.current == history.head:
        return

    if version.current is None:
        is_empty = is_empty_sqlite_database if connection.dialect.name == "sqlite" else is_empty_postgresql_schema

        if not is_empty(connection) and not has_only_empty_version_table(connection):
            raise DatabaseSchemaError(
                DatabaseCode.UNVERSIONED_OBJECTS,
            )

    _upgrade(connection, history.head)

    read_schema_version(
        connection,
        history,
    ).require_current()


async def ensure_database_schema(
    database: Database,
) -> None:
    """在业务服务启动前准备数据库，失败时回滚本次迁移。"""
    history = await load_migration_history()

    async with database.transaction() as session:
        connection = await acquire_migration_connection(session)

        await connection.run_sync(
            _ensure_schema,
            history,
        )
