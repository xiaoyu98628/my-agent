"""验证延迟取连接、重连、业务异常隔离、迁移及数据库清理诊断。"""

import asyncio
import logging
import sqlite3
from pathlib import Path
from socket import gaierror
from unittest.mock import AsyncMock, Mock, patch

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from asyncpg.exceptions import InvalidCatalogNameError, InvalidPasswordError
from sqlalchemy import event, text
from sqlalchemy.engine.interfaces import AdaptedConnection
from sqlalchemy.exc import DBAPIError, EmulatedDBAPIException, IntegrityError, InvalidRequestError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from app.bootstrap.model_registry import load_model_metadata
from app.config.database import DatabaseSettings, PostgreSQLSettings
from app.storage.codes import DatabaseCode
from app.storage.database import Database, open_database
from app.storage.engine import _configure_postgresql, _configure_sqlite, create_database_engine
from app.storage.errors import DatabaseConnectionError, DatabaseConstraintError, DatabaseOperationError
from app.storage.migration import acquire_migration_connection, ensure_database_schema
from app.storage.schema import load_migration_history
from app.storage.session import create_session_factory

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (TimeoutError, DatabaseCode.CONNECTION_TIMEOUT),
        (gaierror, DatabaseCode.DNS_FAILED),
        (ConnectionRefusedError, DatabaseCode.CONNECTION_REFUSED),
        (InvalidPasswordError, DatabaseCode.AUTHENTICATION_FAILED),
        (InvalidCatalogNameError, DatabaseCode.NOT_FOUND),
        (OSError, DatabaseCode.CONNECTION_FAILED),
    ],
)
async def test_postgresql_checkout_error(tmp_path: Path, source: type[Exception], expected: DatabaseCode) -> None:
    pg = PostgreSQLSettings(host="db.example.test", database="demo", username="demo", schema_name="demo")
    engine = create_database_engine(DatabaseSettings(data_dir=tmp_path, driver="postgresql", postgresql=pg))
    db = Database(create_session_factory(engine))
    original = source("private-connect")
    observed = []

    @event.listens_for(engine.sync_engine, "do_connect")
    def observe(*_args: object) -> None:
        observed.append(True)

    try:
        with patch("asyncpg.connect", new_callable=AsyncMock, side_effect=original) as connect:
            with pytest.raises(DatabaseConnectionError) as failure:
                async with db.transaction():
                    pytest.fail("PostgreSQL 应在交出 Session 前完成取连接")
            connect.assert_awaited_once()
        assert observed == [True]
        assert failure.value.error is expected
        assert "private-" not in str(failure.value)
        cause = failure.value.__cause__
        if isinstance(original, (InvalidCatalogNameError, InvalidPasswordError)):
            assert isinstance(cause, DBAPIError)
            assert cause.driver_exception is original
        else:
            assert cause is original
    finally:
        await engine.dispose()


async def test_sqlite_reconnect_after_dispose(tmp_path: Path) -> None:
    engine = create_database_engine(DatabaseSettings(data_dir=tmp_path))
    db = Database(create_session_factory(engine))
    try:
        async with db.transaction() as session:
            assert await session.scalar(text("SELECT 1")) == 1
        await engine.dispose()
        original = sqlite3.OperationalError("private-sqlite-path")
        with patch("sqlite3.connect", side_effect=original), pytest.raises(DatabaseOperationError) as failure:
            async with db.transaction() as session:
                await session.execute(text("SELECT 1"))
        assert failure.value.error is DatabaseCode.OPERATION_FAILED
        assert isinstance(failure.value.__cause__, DBAPIError)
        assert failure.value.__cause__.driver_exception is original
        assert "private" not in str(failure.value)
        async with db.transaction() as session:
            assert await session.scalar(text("PRAGMA foreign_keys")) == 1
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "source", [TimeoutError, PermissionError, ValueError, MemoryError, asyncio.CancelledError, InvalidRequestError]
)
async def test_no_translation_in_business_body(tmp_path: Path, source: type[BaseException]) -> None:
    original = source("private-body")
    async with open_database(DatabaseSettings(data_dir=tmp_path)) as db:
        with pytest.raises(source) as caught:
            async with db.transaction() as session:
                await session.scalar(text("SELECT 1"))
                raise original
        assert caught.value is original
        async with db.transaction() as session:
            assert await session.scalar(text("SELECT 1")) == 1


@pytest.mark.parametrize(
    ("source", "expected", "code"),
    [
        (IntegrityError, DatabaseConstraintError, DatabaseCode.CONSTRAINT_VIOLATION),
        (OperationalError, DatabaseOperationError, DatabaseCode.OPERATION_FAILED),
    ],
)
async def test_transaction_translates_dbapi_errors_raised_by_caller(
    tmp_path: Path,
    source: type[DBAPIError],
    expected: type[DatabaseOperationError],
    code: DatabaseCode,
) -> None:
    # 模拟调用方直接抛错。事务边界按异常类型分类，无法根据来源区分连接。
    original = source(None, None, sqlite3.Error("private-body"))
    async with open_database(DatabaseSettings(data_dir=tmp_path)) as db:
        with pytest.raises(expected) as caught:
            async with db.transaction():
                raise original

        assert caught.value.error is code
        assert caught.value.__cause__ is original
        assert "private-body" not in str(caught.value)


@pytest.mark.parametrize("where", ["history", "upgrade"])
async def test_memory_error_preserves_identity_and_releases_migration_guard(tmp_path: Path, where: str) -> None:
    original = MemoryError()
    async with open_database(DatabaseSettings(data_dir=tmp_path)) as db:
        with pytest.raises(MemoryError) as caught:
            if where == "history":
                with patch.object(ScriptDirectory, "get_heads", side_effect=original):
                    await load_migration_history()
            else:
                with patch.object(command, "upgrade", side_effect=original):
                    await ensure_database_schema(db, metadata=load_model_metadata())
        assert caught.value is original
        await ensure_database_schema(db, metadata=load_model_metadata())


async def test_cancel_with_cleanup_failure(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    dispose = AsyncEngine.dispose

    async def fail(engine: AsyncEngine) -> None:
        await dispose(engine)
        raise OSError("private-error")

    original = asyncio.CancelledError()
    with patch.object(AsyncEngine, "dispose", fail), pytest.raises(asyncio.CancelledError) as caught:
        async with open_database(DatabaseSettings(data_dir=tmp_path)):
            raise original
    assert caught.value is original
    [record] = [r for r in caplog.records if r.getMessage() == "database.dispose_failed"]
    assert record.levelno == logging.ERROR
    assert getattr(record, "diagnostic", None) is DatabaseCode.DISPOSE_FAILED
    assert "private-" not in caplog.text


async def test_real_pool_timeout_and_recovery(tmp_path: Path) -> None:
    settings = DatabaseSettings(data_dir=tmp_path)
    engine = create_async_engine(settings.url, pool_size=1, max_overflow=0, pool_timeout=0.05)
    try:
        async with asyncio.timeout(5), engine.connect():
            db = Database(create_session_factory(engine))
            with pytest.raises(DatabaseOperationError) as failure:
                async with db.transaction() as session:
                    await session.scalar(text("SELECT 1"))
        assert failure.value.error is DatabaseCode.POOL_TIMEOUT
        assert isinstance(failure.value.__cause__, PoolTimeoutError)
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT 1")) == 1
    finally:
        await engine.dispose()


async def test_probe_preserves_sqlalchemy_cause(tmp_path: Path) -> None:
    original = InvalidPasswordError("private-auth")
    wrapped = DBAPIError(None, None, EmulatedDBAPIException("private-driver", original))
    with (
        patch.object(AsyncConnection, "execute", side_effect=wrapped),
        pytest.raises(DatabaseConnectionError) as caught,
    ):
        async with open_database(DatabaseSettings(data_dir=tmp_path)):
            pytest.fail("探测失败后不应交出数据库")
    assert caught.value.error is DatabaseCode.AUTHENTICATION_FAILED
    assert caught.value.__cause__ is wrapped
    assert wrapped.driver_exception is original
    assert "private-" not in str(caught.value)


async def test_sqlite_cursor_close_does_not_hide_original_error() -> None:
    connection = Mock()
    cursor = connection.cursor.return_value
    cursor.fetchone.return_value = (0,)
    cursor.close.side_effect = OSError("private-close")
    with pytest.raises(DatabaseConnectionError) as caught:
        _configure_sqlite(connection, Mock())
    assert caught.value.error is DatabaseCode.FOREIGN_KEYS_DISABLED
    cursor.close.assert_called_once()
    assert "private-" not in str(caught.value.__notes__)


@pytest.mark.parametrize("failure", [MemoryError(), LookupError("private-unexpected")])
async def test_dispose_programming_and_memory_failures_propagate(tmp_path: Path, failure: Exception) -> None:
    dispose = AsyncEngine.dispose

    async def fail(engine: AsyncEngine) -> None:
        await dispose(engine)
        raise failure

    with patch.object(AsyncEngine, "dispose", fail), pytest.raises(type(failure)) as caught:
        async with open_database(DatabaseSettings(data_dir=tmp_path)):
            pass
    assert caught.value is failure


async def test_sqlite_transaction_without_sql_is_lazy(tmp_path: Path) -> None:
    path = tmp_path / "my-agent.sqlite3"
    engine = create_database_engine(DatabaseSettings(data_dir=tmp_path))
    try:
        db = Database(create_session_factory(engine))
        async with db.transaction():
            assert not path.exists()
        assert not path.exists()
    finally:
        await engine.dispose()


async def test_postgresql_migration_reuses_checked_out_connection() -> None:
    session = Mock()
    session.get_bind.return_value.dialect.name = "postgresql"
    connection = Mock()
    connection.run_sync = AsyncMock()
    session.connection = AsyncMock(return_value=connection)
    assert await acquire_migration_connection(session) is connection
    session.connection.assert_awaited_once_with()
    connection.run_sync.assert_awaited_once()


@pytest.mark.parametrize("error", [TypeError, MemoryError, TimeoutError])
async def test_schema_check_classifies_driver_errors_only(tmp_path: Path, error: type[Exception]) -> None:
    pg = PostgreSQLSettings(database="demo", username="demo", schema_name="demo")
    # 在真实异步连接池上触发 checkout，只替换需要 PostgreSQL 服务的驱动调用。
    engine = create_database_engine(DatabaseSettings(data_dir=tmp_path))
    _configure_postgresql(engine, pg)
    original = error("private-schema")
    try:
        failure = DatabaseConnectionError if error is TimeoutError else error
        with patch.object(AdaptedConnection, "run_async", side_effect=original), pytest.raises(failure) as caught:
            async with engine.connect():
                pytest.fail("校验失败不应交出连接")
        if error is TimeoutError:
            assert isinstance(caught.value, DatabaseConnectionError)
            assert caught.value.error is DatabaseCode.SCHEMA_CHECK_FAILED
            assert caught.value.__cause__ is original
        else:
            assert caught.value is original
    finally:
        await engine.dispose()
