"""管理单个数据库的启动检查、事务入口和连接池释放。"""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from socket import gaierror

from asyncpg.exceptions import InvalidAuthorizationSpecificationError, InvalidCatalogNameError
from sqlalchemy import text
from sqlalchemy.exc import (
    DBAPIError,
    DisconnectionError,
    EmulatedDBAPIException,
    IntegrityError,
    NoSuchModuleError,
    SQLAlchemyError,
)
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.config.database import DatabaseSettings
from app.runtime.resources import (
    acquire_in_thread,
    preserve_primary_error,
)
from app.storage.codes import DatabaseCode
from app.storage.engine import DRIVER_ERRORS, create_database_engine
from app.storage.errors import (
    DatabaseConnectionError,
    DatabaseConstraintError,
    DatabaseError,
    DatabaseOperationError,
    DatabaseSetupError,
)
from app.storage.session import create_session_factory

_logger = logging.getLogger(__name__)

_CONNECT_ERRORS = (*DRIVER_ERRORS, DBAPIError, DisconnectionError)


@dataclass(slots=True)
class Database:
    """提供短事务入口，生命周期由 open_database 管理。"""

    _sessions: async_sessionmaker[AsyncSession] = field(repr=False)

    _closed: bool = field(default=False, init=False)

    @asynccontextmanager
    async def transaction(self) -> AsyncGenerator[AsyncSession]:
        """提供独立短事务，成功提交，异常回滚。

        异常转换覆盖连接获取、事务体执行和提交阶段。
        调用方直接抛出的 DBAPI 异常也会按相同规则进行分类。
        普通业务异常和任务取消保持原有传播行为。
        """
        if self._closed:
            raise DatabaseError(DatabaseCode.CLOSED)

        try:
            async with (
                preserve_primary_error(
                    self._sessions(),
                    name="数据库会话",
                ) as session,
                preserve_primary_error(
                    session.begin(),
                    name="数据库事务",
                ),
            ):
                # PostgreSQL 提前获取连接，以便区分连接错误和 SQL 执行错误。
                # SQLite 保留首次连接时指定迁移选项的能力。
                if session.get_bind().dialect.name == "postgresql":
                    try:
                        await session.connection()

                    except _CONNECT_ERRORS as exc:
                        raise DatabaseConnectionError(
                            _connection_code(exc),
                        ) from exc

                yield session

        except PoolTimeoutError as exc:
            raise DatabaseOperationError(
                DatabaseCode.POOL_TIMEOUT,
            ) from exc

        except IntegrityError as exc:
            try:
                driver = exc.driver_exception
            except ValueError:
                driver = None

            raise DatabaseConstraintError(
                DatabaseCode.CONSTRAINT_VIOLATION,
                driver_exception=driver,
            ) from exc

        except (DBAPIError, DisconnectionError) as exc:
            raise DatabaseOperationError(
                DatabaseCode.OPERATION_FAILED,
            ) from exc


def _connection_code(exc: Exception) -> DatabaseCode:
    # 读取原始驱动异常进行分类，保留最外层 SQLAlchemy 异常作为 cause。
    if isinstance(exc, DBAPIError | EmulatedDBAPIException):
        try:
            exc = exc.driver_exception
        except ValueError:
            return DatabaseCode.CONNECTION_FAILED

    match exc:
        case gaierror():
            return DatabaseCode.DNS_FAILED
        case ConnectionRefusedError():
            return DatabaseCode.CONNECTION_REFUSED
        case TimeoutError():
            return DatabaseCode.CONNECTION_TIMEOUT
        case InvalidAuthorizationSpecificationError():
            return DatabaseCode.AUTHENTICATION_FAILED
        case InvalidCatalogNameError():
            return DatabaseCode.NOT_FOUND
        case _:
            return DatabaseCode.CONNECTION_FAILED


async def _check_connection(engine: AsyncEngine) -> None:
    try:
        async with preserve_primary_error(
            engine.connect(),
            name="数据库连接",
        ) as connection:
            await connection.execute(text("SELECT 1"))

    except PoolTimeoutError as exc:
        raise DatabaseConnectionError(DatabaseCode.POOL_TIMEOUT) from exc

    except _CONNECT_ERRORS as exc:
        raise DatabaseConnectionError(_connection_code(exc)) from exc


@asynccontextmanager
async def open_database(settings: DatabaseSettings) -> AsyncGenerator[Database]:
    """检查连接后提供数据库资源，退出前调用方应先结束所有使用任务。"""
    try:
        engine = await acquire_in_thread(
            lambda: create_database_engine(settings),
            lambda engine: engine.dispose(),
            name="database_engine",
        )
    except PermissionError as exc:
        raise DatabaseSetupError(DatabaseCode.PERMISSION_DENIED) from exc
    except (OSError, ValueError, ModuleNotFoundError, NoSuchModuleError) as exc:
        raise DatabaseSetupError(DatabaseCode.SETUP_FAILED) from exc

    try:
        sessions = create_session_factory(engine)
        await _check_connection(engine)
        database = Database(sessions)
        try:
            yield database
        finally:
            database._closed = True
    except BaseException:
        # 保留启动、业务或取消异常，额外的清理故障单独记录。
        try:
            await engine.dispose()
        except Exception as exc:
            _logger.error(
                "database.dispose_failed",
                extra={"error_type": type(exc).__name__, "diagnostic": DatabaseCode.DISPOSE_FAILED},
            )

        raise
    else:
        try:
            await engine.dispose()
        except (*DRIVER_ERRORS, SQLAlchemyError) as exc:
            raise DatabaseOperationError(DatabaseCode.DISPOSE_FAILED) from exc
