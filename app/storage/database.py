"""管理单个数据库的启动检查、事务入口和连接池释放。"""

import asyncio
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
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
    open_in_thread,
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


def _create_engine(settings: DatabaseSettings) -> AsyncEngine:
    """只转换引擎构造阶段的已知异常。"""
    try:
        return create_database_engine(settings)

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


@asynccontextmanager
async def _engine_scope(
    engine: AsyncEngine,
) -> AsyncGenerator[AsyncEngine]:
    """释放数据库引擎，区分独立释放失败和已有业务异常。"""
    failed = False

    try:
        yield engine

    except BaseException as exc:
        failed = not isinstance(exc, GeneratorExit)
        raise

    finally:
        try:
            await engine.dispose()

        except Exception as exc:
            if failed:
                # 原始异常继续传播，额外清理错误只记录安全诊断。
                _logger.error(
                    "database.dispose_failed",
                    extra={
                        "error_type": type(exc).__name__,
                        "diagnostic": DatabaseCode.DISPOSE_FAILED,
                    },
                )

            elif isinstance(
                exc,
                (*DRIVER_ERRORS, SQLAlchemyError),
            ):
                raise DatabaseOperationError(
                    DatabaseCode.DISPOSE_FAILED,
                ) from exc

            else:
                raise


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
async def open_database(
    settings: DatabaseSettings,
) -> AsyncGenerator[Database]:
    """检查连接并提供数据库资源，退出前调用方应结束所有使用任务。"""
    async with open_in_thread(
        lambda: _create_engine(settings),
        lambda engine: engine.dispose(),
        manage=_engine_scope,
        name="database_engine",
    ) as engine:
        sessions = create_session_factory(engine)

        await _check_connection(engine)

        database = Database(sessions)

        try:
            yield database

        finally:
            database._closed = True


@asynccontextmanager
async def repository_transaction[R](
    database: Database,
    factory: Callable[[AsyncSession], R],
    *,
    final_write: bool = False,
    translate: Callable[
        [DatabaseConstraintError],
        Exception | None,
    ]
    | None = None,
) -> AsyncGenerator[R]:
    """管理仓储事务，保护最终写入的提交和资源释放。"""
    try:
        async with AsyncExitStack() as stack:
            session = await stack.enter_async_context(
                database.transaction(),
            )

            yield factory(session)

            if final_write:
                # 提交前最后一次响应取消，仍然允许事务回滚。
                await asyncio.sleep(0)

                # 将事务退出责任完整转交给独立任务。
                ending = asyncio.create_task(
                    stack.pop_all().aclose(),
                    name="database.commit",
                )

                while not ending.done():
                    try:
                        await asyncio.wait((ending,))
                    except asyncio.CancelledError:
                        # 提交已经开始，等待数据库给出实际结果。
                        continue

                ending.result()

    except DatabaseConstraintError as exc:
        mapped = translate(exc) if translate is not None else None

        if mapped is None:
            raise

        raise mapped from exc
