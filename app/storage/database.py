"""管理单个数据库的启动检查、事务入口和连接池释放。"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config.database import DatabaseSettings
from app.storage.engine import create_database_engine
from app.storage.session import create_session_factory

_logger = logging.getLogger(__name__)


@dataclass(slots=True)
class Database:
    """提供短事务入口，生命周期由 open_database 管理。"""

    _sessions: async_sessionmaker[AsyncSession] = field(repr=False)
    _closed: bool = field(default=False, init=False)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        """每次进入都创建独立 Session，正常完成时提交，异常退出时回滚。"""
        if self._closed:
            raise RuntimeError("数据库资源已关闭")

        async with self._sessions.begin() as session:
            yield session


@asynccontextmanager
async def open_database(settings: DatabaseSettings, *, data_dir: Path) -> AsyncIterator[Database]:
    """检查连接后提供数据库资源，退出前调用方应先结束所有使用它的任务。"""
    engine = await asyncio.to_thread(create_database_engine, settings, data_dir=data_dir)

    try:
        sessions = create_session_factory(engine)

        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))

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
