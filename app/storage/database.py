"""管理单个数据库的启动检查、事务入口和连接池释放。"""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, DisconnectionError, IntegrityError, NoSuchModuleError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.config.database import DatabaseSettings
from app.storage.engine import create_database_engine
from app.storage.errors import (
    DatabaseClosedError,
    DatabaseConnectionError,
    DatabaseConstraintError,
    DatabaseOperationError,
    DatabaseSetupError,
)
from app.storage.session import create_session_factory

_logger = logging.getLogger(__name__)


@dataclass(slots=True)
class Database:
    """提供短事务入口，生命周期由 open_database 管理。"""

    _sessions: async_sessionmaker[AsyncSession] = field(repr=False)
    _closed: bool = field(default=False, init=False)

    @asynccontextmanager
    async def transaction(self) -> AsyncGenerator[AsyncSession]:
        """每次进入都创建独立 Session，正常完成时提交，异常退出时回滚。"""
        if self._closed:
            raise DatabaseClosedError("数据库资源已关闭")

        try:
            async with self._sessions.begin() as session:
                yield session
        except IntegrityError as exc:
            raise DatabaseConstraintError("数据库完整性约束冲突") from exc
        except (DBAPIError, DisconnectionError, PoolTimeoutError) as exc:
            raise DatabaseOperationError("数据库操作失败") from exc


async def _check_connection(engine: AsyncEngine) -> None:
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    except (OSError, DBAPIError, DisconnectionError, PoolTimeoutError) as exc:
        raise DatabaseConnectionError("数据库连接检查失败") from exc


@asynccontextmanager
async def open_database(settings: DatabaseSettings, *, data_dir: Path) -> AsyncGenerator[Database]:
    """检查连接后提供数据库资源，退出前调用方应先结束所有使用它的任务。"""
    try:
        engine = await asyncio.to_thread(create_database_engine, settings, data_dir=data_dir)
    except (OSError, ValueError, ModuleNotFoundError, NoSuchModuleError) as exc:
        raise DatabaseSetupError("数据库初始化失败") from exc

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
            _logger.error("database.dispose_failed", extra={"error_type": type(exc).__name__})

        raise
    else:
        await engine.dispose()
