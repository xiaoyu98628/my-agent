"""验证提交失败后的 Session 关闭，以及回滚失败时业务异常和取消信号的优先级。"""

import asyncio
import sqlite3
from pathlib import Path
from threading import Event
from unittest.mock import patch

import aiosqlite
import pytest
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import TextClause, text
from sqlalchemy.exc import IntegrityError, InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.config.database import DatabaseSettings
from app.storage.database import open_database
from app.storage.errors import DatabaseConstraintError

pytestmark = pytest.mark.asyncio


def _fail_next_rollback(monkeypatch: pytest.MonkeyPatch) -> Event:
    # 跳过建连探测时的空回滚。真实撤销写入后模拟驱动报错，只触发一次。
    failed = Event()
    rollback = aiosqlite.Connection.rollback

    async def rollback_once(connection: aiosqlite.Connection) -> None:
        active = connection.in_transaction
        await rollback(connection)
        if active and not failed.is_set():
            failed.set()
            raise sqlite3.OperationalError("private-rollback")

    monkeypatch.setattr(aiosqlite.Connection, "rollback", rollback_once)
    return failed


async def test_commit_failure_closes_escaped_session(tmp_path: Path) -> None:
    async with open_database(DatabaseSettings(data_dir=tmp_path)) as database:
        async with database.transaction() as session:
            await session.execute(text("CREATE TABLE parent (id INTEGER PRIMARY KEY)"))
            await session.execute(text("CREATE TABLE child (id REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)"))
        with pytest.raises(DatabaseConstraintError) as caught:
            async with database.transaction() as failed_session:
                await failed_session.execute(text("INSERT INTO child VALUES (1)"))
        assert isinstance(caught.value.__cause__, IntegrityError)
        # close_resets_only=False 应让离开作用域的 Session 永久失效。
        with pytest.raises(InvalidRequestError):
            async with failed_session.begin():
                pytest.fail("提交失败后旧 Session 仍然可以重新开启事务")


@pytest.mark.parametrize("cancel", [False, True], ids=["business", "cancel"])
async def test_failed_rollback_preserves_primary_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    original = ValueError("业务操作失败")
    async with asyncio.timeout(5), open_database(DatabaseSettings(data_dir=tmp_path)) as database:
        async with database.transaction() as session:
            await session.execute(text("CREATE TABLE notes (id INTEGER PRIMARY KEY)"))

        async def write() -> None:
            async with database.transaction() as session:
                await session.execute(text("INSERT INTO notes VALUES (1)"))
                if cancel:
                    # 让独立任务收到真实取消，不影响 pytest 自身的任务。
                    task = asyncio.current_task()
                    assert task is not None
                    task.cancel()
                    await asyncio.sleep(0)
                raise original

        failed_rollback = _fail_next_rollback(monkeypatch)
        task = asyncio.create_task(write())
        with pytest.raises(asyncio.CancelledError if cancel else ValueError) as caught:
            await task
        assert failed_rollback.is_set()
        if cancel:
            assert task.cancelled()
        else:
            assert caught.value is original
        assert "private-rollback" not in str(getattr(caught.value, "__notes__", ()))
        async with database.transaction() as session:
            assert await session.scalar(text("SELECT count(*) FROM notes")) == 0


async def test_probe_cancellation_survives_connection_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    failed_rollback = _fail_next_rollback(monkeypatch)
    original = asyncio.CancelledError()
    execute = AsyncConnection.execute

    async def probe(connection: AsyncConnection, statement: TextClause) -> None:
        await execute(connection, statement)
        raise original

    with patch.object(AsyncConnection, "execute", probe), pytest.raises(asyncio.CancelledError) as caught:
        async with open_database(DatabaseSettings(data_dir=tmp_path)):
            pytest.fail("连接探测被取消后不应交出数据库")
    assert failed_rollback.is_set()
    assert caught.value is original


async def test_migration_failure_survives_rollback_error(
    project_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    failed_rollback = _fail_next_rollback(monkeypatch)
    original = RuntimeError("迁移脚本执行失败")
    # 通过独立命令的路径执行，使用临时 SQLite 和真实迁移事务。
    with patch.object(MigrationContext, "run_migrations", side_effect=original), pytest.raises(RuntimeError) as caught:
        await asyncio.to_thread(command.upgrade, project_config, "head")
    assert failed_rollback.is_set()
    assert caught.value is original
    assert "private-rollback" not in str(getattr(original, "__notes__", ()))
    await asyncio.to_thread(command.upgrade, project_config, "head")
    await asyncio.to_thread(command.current, project_config, check_heads=True)
