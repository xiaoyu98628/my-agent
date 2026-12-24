"""使用隔离 SQLite 事务验证驱动异常提取、唯一约束和外键识别。"""

import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.config.database import DatabaseSettings
from app.storage.codes import DatabaseCode
from app.storage.constraints import constraint_driver_error, is_sqlite_foreign_key_error, is_sqlite_unique_error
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


async def _driver_error(database: Database, statement: str) -> sqlite3.IntegrityError:
    with pytest.raises(DatabaseConstraintError) as failed:
        async with database.transaction() as session:
            await session.execute(text(statement))
    driver = constraint_driver_error(failed.value)
    assert isinstance(driver, sqlite3.IntegrityError)
    return driver


def test_unknown_constraint_is_not_misclassified() -> None:
    error = DatabaseConstraintError(DatabaseCode.CONSTRAINT_VIOLATION)
    assert constraint_driver_error(error) is None
    error.__cause__ = ValueError("未知异常")
    assert constraint_driver_error(error) is None
    assert not is_sqlite_unique_error(None, columns=("items.name",))
    assert not is_sqlite_foreign_key_error(None, allow_restrict=True)


@pytest.mark.asyncio
async def test_unique_requires_exact_columns_in_order(sqlite_database: Database) -> None:
    driver = await _driver_error(sqlite_database, "INSERT INTO items VALUES (2, 1, 'sample')")
    assert is_sqlite_unique_error(driver, columns=("items.parent_id", "items.name"))
    assert not is_sqlite_unique_error(driver, columns=("items.name", "items.parent_id"))
    assert not is_sqlite_unique_error(driver, columns=("items.name",))
    assert not is_sqlite_unique_error(driver, columns=())
    assert not is_sqlite_foreign_key_error(driver)

    primary = await _driver_error(sqlite_database, "INSERT INTO items VALUES (1, 1, 'other')")
    assert not is_sqlite_unique_error(primary, columns=("items.id",))


@pytest.mark.asyncio
async def test_restrict_trigger_requires_explicit_opt_in(sqlite_database: Database) -> None:
    missing = await _driver_error(sqlite_database, "INSERT INTO items VALUES (2, 9, 'other')")
    assert is_sqlite_foreign_key_error(missing)
    restricted = await _driver_error(sqlite_database, "DELETE FROM parents")
    assert not is_sqlite_foreign_key_error(restricted)
    assert is_sqlite_foreign_key_error(restricted, allow_restrict=True)

    # 自定义触发器与 RESTRICT 可能共用错误码，不能据此误报外键冲突。
    async with sqlite_database.transaction() as session:
        await session.execute(
            text("CREATE TRIGGER guard BEFORE DELETE ON items BEGIN SELECT RAISE(ABORT, 'blocked'); END")
        )
    blocked = await _driver_error(sqlite_database, "DELETE FROM items")
    assert not is_sqlite_foreign_key_error(blocked, allow_restrict=True)
