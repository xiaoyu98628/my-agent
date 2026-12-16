"""验证数据库启动检查、事务入口、取消传播和连接池释放。"""

import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.config.database import DatabaseSettings
from app.storage.database import open_database

pytestmark = pytest.mark.asyncio


@pytest.fixture
def disposed(monkeypatch: pytest.MonkeyPatch) -> list[AsyncEngine]:
    """保留真实清理行为，只记录完成释放的引擎。"""
    engines: list[AsyncEngine] = []
    dispose = AsyncEngine.dispose

    async def track(engine: AsyncEngine, close: bool = True) -> None:
        await dispose(engine, close=close)
        engines.append(engine)

    monkeypatch.setattr(AsyncEngine, "dispose", track)
    return engines


async def test_database_lifetime(tmp_path: Path, disposed: list[AsyncEngine]) -> None:
    async with asyncio.timeout(5), AsyncExitStack() as stack:
        database = await stack.enter_async_context(open_database(DatabaseSettings(), data_dir=tmp_path))
        # 首次业务事务之前就应完成连接检查，并归还 SQLite 唯一的连接。
        assert (tmp_path / "my-agent.sqlite3").is_file()
        assert not disposed
        async with database.transaction() as first:
            await first.execute(text("CREATE TABLE notes (id INTEGER PRIMARY KEY)"))
            await first.execute(text("INSERT INTO notes VALUES (1)"))

        async with database.transaction() as second:
            assert second is not first
            assert await second.scalar(text("SELECT id FROM notes")) == 1

    assert len(disposed) == 1
    with pytest.raises(RuntimeError, match="数据库资源已关闭"):
        async with database.transaction():
            pytest.fail("资源关闭后不应重新打开连接池")


@pytest.mark.parametrize("stage", ["factory", "probe"])
async def test_setup_failure_disposes_engine(tmp_path: Path, disposed: list[AsyncEngine], stage: str) -> None:
    original = LookupError(stage)
    fault = (
        patch("app.storage.database.create_session_factory", side_effect=original)
        if stage == "factory"
        else patch.object(AsyncConnection, "execute", side_effect=original)
    )
    with fault, pytest.raises(LookupError) as failure:
        async with open_database(DatabaseSettings(), data_dir=tmp_path):
            pytest.fail("启动检查失败时不应交出数据库资源")

    assert failure.value is original
    assert len(disposed) == 1


async def test_business_error_rolls_back_without_closing_database(tmp_path: Path, disposed: list[AsyncEngine]) -> None:
    original = TimeoutError("业务操作超时")
    async with asyncio.timeout(5), open_database(DatabaseSettings(), data_dir=tmp_path) as database:
        async with database.transaction() as session:
            await session.execute(text("CREATE TABLE notes (id INTEGER PRIMARY KEY)"))

        with pytest.raises(TimeoutError) as failure:
            async with database.transaction() as session:
                await session.execute(text("INSERT INTO notes VALUES (1)"))
                raise original

        assert failure.value is original
        assert not disposed
        async with database.transaction() as session:
            assert await session.scalar(text("SELECT count(*) FROM notes")) == 0

    assert len(disposed) == 1


async def test_cancellation_disposes_engine(tmp_path: Path, disposed: list[AsyncEngine]) -> None:
    ready = asyncio.Event()

    async def run() -> None:
        async with open_database(DatabaseSettings(), data_dir=tmp_path) as database:
            async with database.transaction() as session:
                await session.execute(text("SELECT 1"))
                ready.set()
                await asyncio.Event().wait()

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        task = group.create_task(run())
        await ready.wait()
        task.cancel()

    assert task.cancelled()
    assert len(disposed) == 1


@pytest.mark.parametrize("body_failed", [False, True])
async def test_disposal_failure_keeps_primary_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, body_failed: bool
) -> None:
    original = ValueError("业务失败")
    cleanup = OSError("private-cleanup-marker")
    dispose = AsyncEngine.dispose

    async def fail_after_dispose(engine: AsyncEngine) -> None:
        await dispose(engine)
        raise cleanup

    monkeypatch.setattr(AsyncEngine, "dispose", fail_after_dispose)
    expected = original if body_failed else cleanup
    with pytest.raises(type(expected)) as failure:
        async with open_database(DatabaseSettings(), data_dir=tmp_path):
            if body_failed:
                raise original

    assert failure.value is expected
    events = [record for record in caplog.records if record.getMessage() == "database.dispose_failed"]
    assert len(events) == int(body_failed)
    assert "private-cleanup-marker" not in caplog.text
