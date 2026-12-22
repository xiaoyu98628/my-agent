"""管理单个数据库的启动检查、事务入口和连接池释放。"""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from socket import gaierror

from asyncpg.exceptions import (
    InvalidAuthorizationSpecificationError,
    InvalidCatalogNameError,
)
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
from app.storage.codes import DatabaseCode
from app.storage.engine import DRIVER_ERRORS, create_database_engine
from app.storage.errors import (
    DatabaseClosedError,
    DatabaseConnectionError,
    DatabaseConstraintError,
    DatabaseOperationError,
    DatabaseSetupError,
)
from app.storage.session import (
    create_session_factory,
    preserve_primary_error,
)

_logger = logging.getLogger(__name__)

_CONNECT_ERRORS = (
    *DRIVER_ERRORS,
    DBAPIError,
    DisconnectionError,
)


@dataclass(slots=True)
class Database:
    """提供短事务入口，生命周期由 open_database 管理。"""

    _sessions: async_sessionmaker[AsyncSession] = field(
        repr=False,
    )

    _closed: bool = field(
        default=False,
        init=False,
    )

    @asynccontextmanager
    async def transaction(
        self,
    ) -> AsyncGenerator[AsyncSession]:
        """独立短事务，成功提交，异常回滚。PostgreSQL 进入时取连接，SQLite 按需取连接。"""
        if self._closed:
            raise DatabaseClosedError(DatabaseCode.CLOSED)

        try:
            async with (
                preserve_primary_error(self._sessions()) as session,
                preserve_primary_error(session.begin()),
            ):
                # asyncpg 建连时可能直接抛出网络异常。
                # SQLite 保留首次取连接时的迁移选项。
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
            raise DatabaseConstraintError(
                DatabaseCode.CONSTRAINT_VIOLATION,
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
        ) as connection:
            await connection.execute(text("SELECT 1"))

    except PoolTimeoutError as exc:
        raise DatabaseConnectionError(
            DatabaseCode.POOL_TIMEOUT,
        ) from exc

    except _CONNECT_ERRORS as exc:
        raise DatabaseConnectionError(
            _connection_code(exc),
        ) from exc


@asynccontextmanager
async def open_database(
    settings: DatabaseSettings,
) -> AsyncGenerator[Database]:
    """检查连接后提供数据库资源，退出前调用方应先结束所有使用任务。"""
    try:
        engine = await asyncio.to_thread(
            create_database_engine,
            settings,
        )

    except PermissionError as exc:
        raise DatabaseSetupError(
            DatabaseCode.PERMISSION_DENIED,
        ) from exc

    except (
        OSError,
        ValueError,
        ModuleNotFoundError,
        NoSuchModuleError,
    ) as exc:
        raise DatabaseSetupError(
            DatabaseCode.SETUP_FAILED,
        ) from exc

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
                extra={
                    "error_type": type(exc).__name__,
                    "diagnostic": DatabaseCode.DISPOSE_FAILED,
                },
            )

        raise

    else:
        try:
            await engine.dispose()

        except (*DRIVER_ERRORS, SQLAlchemyError) as exc:
            raise DatabaseOperationError(
                DatabaseCode.DISPOSE_FAILED,
            ) from exc
