"""验证数据库启动检查、事务入口、取消传播和连接池释放。"""

import asyncio
import threading
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack
from pathlib import Path
from socket import gaierror
from unittest.mock import AsyncMock, patch

import pytest
from asyncpg.exceptions import InvalidCatalogNameError, InvalidPasswordError
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.config.database import DatabaseSettings, PostgreSQLSettings
from app.storage import database as database_module
from app.storage.codes import DatabaseCode
from app.storage.database import open_database
from app.storage.errors import (
    DatabaseConnectionError,
    DatabaseConstraintError,
    DatabaseError,
    DatabaseOperationError,
    DatabaseSetupError,
)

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


async def test_cancel_during_engine_construction_disposes_returned_engine(
    tmp_path: Path, disposed: list[AsyncEngine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """取消发生在构造线程返回之前时，应接管并释放已构造的引擎。"""
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    returned = threading.Event()
    created: list[AsyncEngine] = []
    create = database_module.create_database_engine

    def construct(settings: DatabaseSettings) -> AsyncEngine:
        engine = create(settings)
        created.append(engine)
        loop.call_soon_threadsafe(started.set)
        if not release.wait(5):
            raise TimeoutError("引擎构造未获放行")
        returned.set()
        return engine

    async def start() -> None:
        async with open_database(DatabaseSettings(data_dir=tmp_path)):
            pytest.fail("已取消的启动不能交出数据库")

    monkeypatch.setattr(database_module, "create_database_engine", construct)
    async with asyncio.timeout(10):
        owner = asyncio.create_task(start())
        try:
            await started.wait()
            owner.cancel()
            await asyncio.sleep(0)
        finally:
            release.set()
            (outcome,) = await asyncio.gather(owner, return_exceptions=True)
        assert isinstance(outcome, asyncio.CancelledError)
        assert await asyncio.to_thread(returned.wait, 2)
        (engine,) = created
        try:
            assert disposed == [engine]
        finally:
            if engine not in disposed:
                await engine.dispose()


async def test_database_lifetime(tmp_path: Path, disposed: list[AsyncEngine]) -> None:
    async with asyncio.timeout(5), AsyncExitStack() as stack:
        database = await stack.enter_async_context(open_database(DatabaseSettings(data_dir=tmp_path)))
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
    with pytest.raises(DatabaseError, match="数据库资源已关闭") as failure:
        async with database.transaction():
            pytest.fail("资源关闭后不应重新打开连接池")
    assert failure.value.error is DatabaseCode.CLOSED


async def test_invalid_data_dir_fails_before_engine_creation(disposed: list[AsyncEngine]) -> None:
    with pytest.raises(DatabaseSetupError) as failure:
        async with open_database(DatabaseSettings(data_dir=Path("relative"))):
            pytest.fail("路径无效时不应交出数据库资源")

    assert isinstance(failure.value.__cause__, ValueError)
    assert not disposed


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (TimeoutError, DatabaseCode.CONNECTION_TIMEOUT),
        (PoolTimeoutError, DatabaseCode.POOL_TIMEOUT),
        (gaierror, DatabaseCode.DNS_FAILED),
        (ConnectionRefusedError, DatabaseCode.CONNECTION_REFUSED),
        (InvalidPasswordError, DatabaseCode.AUTHENTICATION_FAILED),
        (InvalidCatalogNameError, DatabaseCode.NOT_FOUND),
        (OSError, DatabaseCode.CONNECTION_FAILED),
    ],
)
async def test_postgresql_connect_failure_during_startup(
    tmp_path: Path, disposed: list[AsyncEngine], source: type[Exception], expected: DatabaseCode
) -> None:
    settings = DatabaseSettings(
        data_dir=tmp_path,
        driver="postgresql",
        postgresql=PostgreSQLSettings(
            host="db.example.test", database="agent_test", username="demo", schema_name="public"
        ),
    )
    original = source("private-connection-marker")
    with (
        patch("asyncpg.connect", new_callable=AsyncMock, side_effect=original) as connect,
        pytest.raises(DatabaseConnectionError) as failure,
    ):
        async with open_database(settings):
            pytest.fail("连接失败时不应交出数据库资源")

    connect.assert_awaited_once()
    assert failure.value.error is expected
    cause = failure.value.__cause__
    if isinstance(original, (InvalidPasswordError, InvalidCatalogNameError)):
        # SQLAlchemy 包装 asyncpg 异常后，分类仍应基于原始驱动错误。
        assert isinstance(cause, DBAPIError)
        assert cause.driver_exception is original
    else:
        assert cause is original
    assert "private-connection-marker" not in str(failure.value)
    assert len(disposed) == 1


async def test_database_directory_permission_denied(tmp_path: Path, disposed: list[AsyncEngine]) -> None:
    original = PermissionError("private-path-marker")
    settings = DatabaseSettings(data_dir=tmp_path)
    with patch.object(Path, "mkdir", side_effect=original), pytest.raises(DatabaseSetupError) as failure:
        async with open_database(settings):
            pytest.fail("无法创建目录时不应交出数据库资源")
    assert failure.value.error is DatabaseCode.PERMISSION_DENIED
    assert failure.value.__cause__ is original
    assert "private-path-marker" not in str(failure.value)
    assert not disposed


@pytest.mark.parametrize("stage", ["factory", "probe"])
async def test_setup_failure_disposes_engine(tmp_path: Path, disposed: list[AsyncEngine], stage: str) -> None:
    original = LookupError(stage)
    fault = (
        patch("app.storage.database.create_session_factory", side_effect=original)
        if stage == "factory"
        else patch.object(AsyncConnection, "execute", side_effect=original)
    )
    with fault, pytest.raises(LookupError) as failure:
        async with open_database(DatabaseSettings(data_dir=tmp_path)):
            pytest.fail("启动检查失败时不应交出数据库资源")

    assert failure.value is original
    assert len(disposed) == 1


async def test_business_error_rolls_back_without_closing_database(tmp_path: Path, disposed: list[AsyncEngine]) -> None:
    original = TimeoutError("业务操作超时")
    async with asyncio.timeout(5), open_database(DatabaseSettings(data_dir=tmp_path)) as database:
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


async def test_duplicate_value_rolls_back_entire_transaction(tmp_path: Path) -> None:
    marker = "private-note-marker"
    insert = text("INSERT INTO notes (title) VALUES (:title)")
    async with asyncio.timeout(5), open_database(DatabaseSettings(data_dir=tmp_path)) as database:
        async with database.transaction() as session:
            await session.execute(text("CREATE TABLE notes (title TEXT UNIQUE)"))
            await session.execute(insert, {"title": marker})

        with pytest.raises(DatabaseConstraintError) as failure:
            async with database.transaction() as session:
                await session.execute(insert, {"title": "draft"})
                await session.execute(insert, {"title": marker})

        assert isinstance(failure.value.__cause__, IntegrityError)
        assert failure.value.error is DatabaseCode.CONSTRAINT_VIOLATION
        assert marker not in str(failure.value)
        async with database.transaction() as session:
            assert list(await session.scalars(text("SELECT title FROM notes"))) == [marker]


async def test_deferred_foreign_key_violation_on_commit(tmp_path: Path) -> None:
    async with asyncio.timeout(5), open_database(DatabaseSettings(data_dir=tmp_path)) as database:
        async with database.transaction() as session:
            await session.execute(text("CREATE TABLE parent (id INTEGER PRIMARY KEY)"))
            await session.execute(
                text("CREATE TABLE child (parent_id INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)")
            )

        # INSERT 成功后才会在提交时检查外键，异常转换必须覆盖事务退出阶段。
        inserted = False
        with pytest.raises(DatabaseConstraintError) as failure:
            async with database.transaction() as session:
                await session.execute(text("INSERT INTO child VALUES (1)"))
                inserted = True

        assert inserted
        assert isinstance(failure.value.__cause__, IntegrityError)
        async with database.transaction() as session:
            assert await session.scalar(text("SELECT count(*) FROM child")) == 0


async def test_invalid_sql_is_not_a_constraint_error(tmp_path: Path) -> None:
    async with open_database(DatabaseSettings(data_dir=tmp_path)) as database:
        with pytest.raises(DatabaseOperationError) as failure:
            async with database.transaction() as session:
                await session.execute(text("SELECT * FROM missing_table"))

        assert not isinstance(failure.value, DatabaseConstraintError)
        assert failure.value.error is DatabaseCode.OPERATION_FAILED
        assert isinstance(failure.value.__cause__, OperationalError)
        assert "missing_table" not in str(failure.value)


async def test_pool_timeout_is_a_database_operation_error(tmp_path: Path) -> None:
    original = PoolTimeoutError("private-pool-marker")
    async with open_database(DatabaseSettings(data_dir=tmp_path)) as database:
        with patch.object(Engine, "connect", side_effect=original), pytest.raises(DatabaseOperationError) as failure:
            async with database.transaction() as session:
                await session.execute(text("SELECT 1"))

        assert failure.value.__cause__ is original
        assert failure.value.error is DatabaseCode.POOL_TIMEOUT
        assert "private-pool-marker" not in str(failure.value)


async def test_cancellation_disposes_engine(tmp_path: Path, disposed: list[AsyncEngine]) -> None:
    ready = asyncio.Event()

    async def run() -> None:
        async with open_database(DatabaseSettings(data_dir=tmp_path)) as database:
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


@pytest.mark.parametrize("failed", [False, True], ids=["normal", "business"])
async def test_late_cancel_waits_for_database_disposal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed: bool
) -> None:
    """释放过程不应被二次取消中断，先发生的业务异常优先。"""
    closing, release = asyncio.Event(), asyncio.Event()
    calls: list[str] = []
    pending: list[AsyncEngine] = []
    original = AsyncEngine.dispose
    primary = ValueError("business")

    async def delayed(engine: AsyncEngine) -> None:
        calls.append("start")
        pending.append(engine)
        closing.set()
        await release.wait()
        await original(engine)
        pending.remove(engine)
        calls.append("done")

    monkeypatch.setattr(AsyncEngine, "dispose", delayed)

    async def run() -> None:
        async with open_database(DatabaseSettings(data_dir=tmp_path)):
            if failed:
                raise primary

    async with asyncio.timeout(5):
        owner = asyncio.create_task(run())
        try:
            await closing.wait()
            for reason in ("late", "again"):
                owner.cancel(reason)
                await asyncio.sleep(0)
        finally:
            release.set()
            (outcome,) = await asyncio.gather(owner, return_exceptions=True)
            # 在测试任务内兜底，防止重复取消打断真实的 SQLite 连接清理。
            for engine in pending:
                await original(engine)

    assert calls == ["start", "done"]
    if failed:
        assert outcome is primary
    else:
        assert isinstance(outcome, asyncio.CancelledError)


@pytest.mark.parametrize("case", ["normal", "business", "generator-close"])
async def test_disposal_failure_keeps_primary_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    body_failed = case == "business"
    original = ValueError("业务失败")
    cleanup = OSError("private-cleanup-marker")
    dispose = AsyncEngine.dispose

    async def fail_after_dispose(engine: AsyncEngine) -> None:
        await dispose(engine)
        raise cleanup

    monkeypatch.setattr(AsyncEngine, "dispose", fail_after_dispose)

    async def rows() -> AsyncGenerator[int]:
        async with open_database(DatabaseSettings(data_dir=tmp_path)) as database:
            async with database.transaction() as session:
                result = await session.scalar(text("SELECT 1"))
            yield result

    expected = ValueError if body_failed else DatabaseOperationError
    with pytest.raises(expected) as failure:
        if case == "generator-close":
            source = rows()
            assert await anext(source) == 1
            await source.aclose()
        else:
            async with open_database(DatabaseSettings(data_dir=tmp_path)):
                if body_failed:
                    raise original

    if body_failed:
        assert failure.value is original
    else:
        assert isinstance(failure.value, DatabaseOperationError)
        assert failure.value.error is DatabaseCode.DISPOSE_FAILED
        assert failure.value.__cause__ is cleanup
        assert "private-cleanup-marker" not in str(failure.value)
    events = [record for record in caplog.records if record.getMessage() == "database.dispose_failed"]
    assert len(events) == int(body_failed)
    if body_failed:
        assert getattr(events[0], "diagnostic", None) is DatabaseCode.DISPOSE_FAILED
    assert "private-cleanup-marker" not in caplog.text
