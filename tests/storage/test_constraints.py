"""使用隔离 SQLite 事务验证驱动异常提取、唯一约束和外键识别。"""

import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import PropertyMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.config.database import DatabaseSettings
from app.storage.codes import DatabaseCode
from app.storage.constraints import is_sqlite_foreign_key_error, is_sqlite_unique_error, named_constraint
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseConstraintError


@pytest_asyncio.fixture
async def sqlite_database(tmp_path: Path) -> AsyncIterator[Database]:
    async with open_database(DatabaseSettings(data_dir=tmp_path)) as database:
        async with database.transaction() as session:
            await session.execute(text("CREATE TABLE parents (id INTEGER PRIMARY KEY)"))
            await session.execute(
                text(
                    """CREATE TABLE items (
                        id INTEGER PRIMARY KEY,
                        parent_id INTEGER REFERENCES parents(id) ON DELETE RESTRICT,
                        name TEXT NOT NULL,
                        UNIQUE (parent_id, name)
                    )"""
                )
            )
            await session.execute(text("INSERT INTO parents VALUES (1)"))
            await session.execute(text("INSERT INTO items VALUES (1, 1, 'sample')"))
        yield database


async def _constraint_error(database: Database, statement: str) -> DatabaseConstraintError:
    with pytest.raises(DatabaseConstraintError) as failed:
        async with database.transaction() as session:
            await session.execute(text(statement))

    error = failed.value
    assert isinstance(error.__cause__, IntegrityError)
    assert isinstance(error.driver_exception, sqlite3.IntegrityError)
    assert error.driver_exception is error.__cause__.driver_exception
    return error


@pytest.mark.asyncio
async def test_driver_unavailable_preserves_constraint(sqlite_database: Database) -> None:
    original = IntegrityError(None, None, RuntimeError("private-marker"))
    with (
        patch.object(IntegrityError, "driver_exception", new_callable=PropertyMock, side_effect=ValueError),
        pytest.raises(DatabaseConstraintError) as caught,
    ):
        async with sqlite_database.transaction():
            raise original

    assert caught.value.__cause__ is original
    assert caught.value.driver_exception is None
    assert "private-marker" not in str(caught.value)


def test_unknown_constraint_is_not_misclassified() -> None:
    error = DatabaseConstraintError(DatabaseCode.CONSTRAINT_VIOLATION)
    assert error.driver_exception is None
    # 即使随后出现异常链，也不能从链中重新推断驱动约束。
    error.__cause__ = IntegrityError(None, None, sqlite3.IntegrityError("unknown"))
    assert error.driver_exception is None
    assert named_constraint(error) is None
    assert not is_sqlite_unique_error(error, columns=("items.name",))
    assert not is_sqlite_foreign_key_error(error, allow_restrict=True)


@pytest.mark.asyncio
async def test_unique_requires_exact_columns_in_order(sqlite_database: Database) -> None:
    error = await _constraint_error(sqlite_database, "INSERT INTO items VALUES (2, 1, 'sample')")
    assert is_sqlite_unique_error(error, columns=("items.parent_id", "items.name"))
    assert not is_sqlite_unique_error(error, columns=("items.name", "items.parent_id"))
    assert not is_sqlite_unique_error(error, columns=("items.name",))
    assert not is_sqlite_unique_error(error, columns=())
    assert not is_sqlite_foreign_key_error(error)

    primary = await _constraint_error(sqlite_database, "INSERT INTO items VALUES (1, 1, 'other')")
    assert not is_sqlite_unique_error(primary, columns=("items.id",))


@pytest.mark.asyncio
async def test_restrict_trigger_requires_explicit_opt_in(sqlite_database: Database) -> None:
    missing = await _constraint_error(sqlite_database, "INSERT INTO items VALUES (2, 9, 'other')")
    assert is_sqlite_foreign_key_error(missing)
    restricted = await _constraint_error(sqlite_database, "DELETE FROM parents")
    assert not is_sqlite_foreign_key_error(restricted)
    assert is_sqlite_foreign_key_error(restricted, allow_restrict=True)

    # 自定义触发器与 RESTRICT 可能共用错误码，不能据此误报外键冲突。
    async with sqlite_database.transaction() as session:
        await session.execute(
            text("CREATE TRIGGER guard BEFORE DELETE ON items BEGIN SELECT RAISE(ABORT, 'blocked'); END")
        )
    blocked = await _constraint_error(sqlite_database, "DELETE FROM items")
    assert not is_sqlite_foreign_key_error(blocked, allow_restrict=True)
