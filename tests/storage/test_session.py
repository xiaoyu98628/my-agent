"""通过临时 SQLite 数据库验证异步 Session 的事务、隔离和释放行为。"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError, InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.config.database import DatabaseSettings
from app.storage.engine import create_database_engine
from app.storage.session import create_session_factory

pytestmark = pytest.mark.asyncio


class _Base(DeclarativeBase):
    pass


class _Note(_Base):
    __tablename__ = "test_notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(unique=True)


@pytest_asyncio.fixture
async def sessions(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_database_engine(DatabaseSettings(), data_dir=tmp_path)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_Base.metadata.create_all)
        yield create_session_factory(engine)
    finally:
        await engine.dispose()


async def _titles(sessions: async_sessionmaker[AsyncSession]) -> list[str]:
    # 使用新 Session 读取实际提交的结果，同时检查单连接池能否再次借出连接。
    async with asyncio.timeout(5), sessions.begin() as session:
        return list(await session.scalars(select(_Note.title).order_by(_Note.title)))


async def test_explicit_transaction_required(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions() as session:
        with pytest.raises(InvalidRequestError):
            await session.execute(select(_Note))

        async with session.begin():
            session.add(_Note(title="explicit"))

    assert await _titles(sessions) == ["explicit"]


async def test_flush_and_commit_keep_loaded_attributes(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions.begin() as session:
        note = _Note(title="saved")
        session.add(note)
        await session.flush()
        note_id = note.id
        assert note_id > 0

    assert inspect(note).detached
    assert (note.id, note.title) == (note_id, "saved")
    assert await _titles(sessions) == ["saved"]


async def test_closed_session_cannot_be_reused(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions.begin() as session:
        await session.execute(select(_Note))

    with pytest.raises(InvalidRequestError):
        async with session.begin():
            pytest.fail("已经关闭的 Session 不能再次启动事务")


async def test_error_after_flush_rolls_back(sessions: async_sessionmaker[AsyncSession]) -> None:
    with pytest.raises(RuntimeError, match="abort"):
        async with sessions.begin() as session:
            session.add(_Note(title="draft"))
            await session.flush()
            raise RuntimeError("abort")

    assert await _titles(sessions) == []


async def test_commit_failure_rolls_back_prior_flush(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions.begin() as session:
        session.add(_Note(title="existing"))

    with pytest.raises(IntegrityError):
        async with sessions.begin() as session:
            session.add(_Note(title="draft"))
            await session.flush()
            # 唯一约束在退出上下文自动 flush 时触发。
            session.add(_Note(title="existing"))

    assert await _titles(sessions) == ["existing"]


async def test_cancel_releases_connection_and_rolls_back(sessions: async_sessionmaker[AsyncSession]) -> None:
    flushed = asyncio.Event()

    async def write() -> None:
        async with sessions.begin() as session:
            session.add(_Note(title="cancelled"))
            await session.flush()
            flushed.set()
            await asyncio.Event().wait()

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        task = group.create_task(write())
        await flushed.wait()
        task.cancel()

    assert task.cancelled()
    assert await _titles(sessions) == []


async def test_concurrent_tasks_get_independent_sessions(sessions: async_sessionmaker[AsyncSession]) -> None:
    ready = asyncio.Barrier(2)

    async def write(title: str) -> AsyncSession:
        async with sessions.begin() as session:
            # 首次 SQL 前同步两个任务，避免一个任务持有唯一连接等待另一个任务。
            await ready.wait()
            session.add(_Note(title=title))
        return session

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        first = group.create_task(write("first"))
        second = group.create_task(write("second"))

    assert first.result() is not second.result()
    assert await _titles(sessions) == ["first", "second"]
