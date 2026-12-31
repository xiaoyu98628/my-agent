"""用独立 Python 进程验证应用启动和 Alembic 命令在同一数据库上的迁移互斥。"""

import asyncio
from collections.abc import Generator
from contextlib import contextmanager
from multiprocessing import get_context
from multiprocessing.connection import Connection as Pipe
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import CommandLine, Config
from sqlalchemy import event, inspect
from sqlalchemy.engine import Connection, Engine

from app.bootstrap.build import open_application_database
from app.bootstrap.model_registry import load_model_metadata
from app.config import settings
from app.config.database import DatabaseSettings
from app.storage.database import open_database
from tests.storage.schema_checks import check_schema_version

_INI = str(Path(__file__).resolve().parents[2] / "app/storage/alembic.ini")


class _InjectedError(RuntimeError):
    """在真实版本写入后中断 CLI 迁移。"""


async def _startup(database: DatabaseSettings) -> None:
    async with open_application_database(database):
        pass


def _receive(pipe: Pipe) -> str:
    if not pipe.poll(20):
        raise TimeoutError("等待迁移进程事件超时")
    return pipe.recv()


def _is_lock(sql: str) -> bool:
    return sql == "BEGIN IMMEDIATE" or "pg_advisory_xact_lock" in sql


def _observe_sql(pipe: Pipe, fail: bool) -> None:
    # 只在子进程中观察真实 SQL。管道只传递固定事件名，不发送 SQL、参数或配置。

    @event.listens_for(Engine, "before_cursor_execute")
    def before(_conn: Connection, _cursor: object, sql: str, *_args: object) -> None:
        if _is_lock(sql):
            pipe.send("waiting")
        elif sql.lstrip().startswith("CREATE TABLE"):
            pipe.send("create")
        elif sql.lstrip().startswith("SELECT") and "alembic_version" in sql:
            pipe.send("version")

    @event.listens_for(Engine, "after_cursor_execute")
    def after(_conn: Connection, _cursor: object, sql: str, *_args: object) -> None:
        if _is_lock(sql):
            pipe.send("acquired")
        if fail and sql.lstrip().startswith("INSERT INTO alembic_version"):
            pipe.send("rolling-back")
            if _receive(pipe) != "release":
                raise RuntimeError("迁移回滚未获放行")
            raise _InjectedError


def _worker(database: DatabaseSettings, entry: str, pause: bool, pipe: Pipe) -> None:
    _observe_sql(pipe, entry == "failing-cli")

    @event.listens_for(Engine, "commit")
    def commit(_conn: Connection) -> None:
        if pause:
            # 版本记录已写入，真实事务还未提交，另一进程此时必须等待。
            pipe.send("committing")
            if _receive(pipe) != "release":
                raise RuntimeError("迁移提交未获放行")

    # spawn 不继承父进程的补丁。仅注入测试库，保留真实 CLI 参数解析和 env.py。
    with pipe, patch.object(settings, "Settings", return_value=SimpleNamespace(database=database)):
        if entry == "app":
            asyncio.run(_startup(database))
        elif entry == "api":
            command.upgrade(Config(_INI), "head")
        elif entry == "failing-cli":
            with pytest.raises(_InjectedError):
                CommandLine().main(["-c", _INI, "upgrade", "head"])
        else:
            args = ["current"] if entry == "current" else ["upgrade", "head"]
            CommandLine().main(["-c", _INI, *args])
        pipe.send("done")


@contextmanager
def _process(database: DatabaseSettings, entry: str, *, pause: bool = False) -> Generator[Pipe]:
    # 独立解释器避免继承父进程中的事件循环、连接池或 Alembic 全局状态。
    ctx = get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_worker, args=(database, entry, pause, child))
    with parent, child:
        process.start()
        child.close()
        try:
            yield parent
            process.join(timeout=10)
            assert process.exitcode == 0, f"{entry} 进程退出码为 {process.exitcode}"
        finally:
            if process.is_alive():
                process.kill()
                process.join(timeout=5)
            process.close()


def _after_creation(pipe: Pipe) -> str:
    assert _receive(pipe) == "create"
    while (message := _receive(pipe)) in {"create", "version"}:
        pass
    return message


def _run_pair(database: DatabaseSettings, first: str, second: str) -> None:
    if database.postgresql is not None:
        assert database.postgresql.schema_name.startswith("agent_test_")

    with _process(database, first, pause=True) as owner:
        assert _receive(owner) == "waiting"
        assert _receive(owner) == "acquired"
        rollback = first == "failing-cli"
        assert _after_creation(owner) == ("rolling-back" if rollback else "committing")

        with _process(database, second) as other:
            if second == "current":
                # 查询可以在持锁方尚未提交时读到旧状态，不应获取写锁。
                assert _receive(other) == "done"
            else:
                assert _receive(other) == "waiting"
                assert not other.poll(0.2), "持锁方未提交，第二个进程就继续执行了"

            owner.send("release")
            assert _receive(owner) == "done"
            if second != "current":
                assert _receive(other) == "acquired"
                if rollback:
                    # 首个进程回滚后，等待方应能独立完成空库初始化。
                    assert _after_creation(other) == "done"
                else:
                    # 后到者必须读取刚提交的版本，不应尝试重复建表。
                    assert _receive(other) == "version"
                    assert _receive(other) == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second"),
    [("app", "cli"), ("cli", "app"), ("cli", "cli"), ("app", "api"), ("app", "current"), ("failing-cli", "app")],
)
async def test_migration_across_processes(startup_settings: DatabaseSettings, first: str, second: str) -> None:
    await asyncio.to_thread(_run_pair, startup_settings, first, second)

    # 两个进程退出后，再从独立连接核对持久化结果。
    async with open_database(startup_settings) as database:
        await check_schema_version(database)
        async with database.transaction() as session:
            connection = await session.connection()
            tables = await connection.run_sync(lambda conn: inspect(conn).get_table_names())
            assert set(tables) == set(load_model_metadata().tables) | {"alembic_version"}
            rows = await connection.exec_driver_sql("SELECT slot, state, revision FROM file_store_metadata")
            assert rows.one() == (1, "unbound", 1)
