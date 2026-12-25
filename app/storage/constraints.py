"""识别数据库驱动提供的约束信息，业务含义由领域持久化模块判断。"""

import sqlite3
from dataclasses import dataclass
from typing import Literal

from asyncpg.exceptions import (
    ForeignKeyViolationError,
    RestrictViolationError,
    UniqueViolationError,
)

from app.storage.errors import DatabaseConstraintError

type ConstraintKind = Literal["unique", "foreign_key", "restrict"]


@dataclass(frozen=True, slots=True)
class NamedConstraint:
    """数据库明确报告的表名、约束名和约束类型。"""

    kind: ConstraintKind
    table: str
    name: str


def named_constraint(
    error: DatabaseConstraintError,
) -> NamedConstraint | None:
    """读取 PostgreSQL 能明确识别的约束身份。"""
    driver = error.driver_exception

    kind: ConstraintKind

    match driver:
        case UniqueViolationError():
            kind = "unique"

        case ForeignKeyViolationError():
            kind = "foreign_key"

        case RestrictViolationError():
            kind = "restrict"

        case _:
            return None

    table = getattr(driver, "table_name", None)
    name = getattr(driver, "constraint_name", None)

    if not isinstance(table, str) or not table:
        return None

    if not isinstance(name, str) or not name:
        return None

    return NamedConstraint(
        kind=kind,
        table=table,
        name=name,
    )


def is_sqlite_foreign_key_error(
    error: DatabaseConstraintError,
    *,
    allow_restrict: bool = False,
) -> bool:
    """识别 SQLite 外键冲突，删除操作可额外识别 RESTRICT。"""
    driver = error.driver_exception

    if not isinstance(driver, sqlite3.IntegrityError):
        return False

    code = getattr(driver, "sqlite_errorcode", None)

    if code == sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY:
        return True

    return (
        allow_restrict
        and code == sqlite3.SQLITE_CONSTRAINT_TRIGGER
        and driver.args == ("FOREIGN KEY constraint failed",)
    )


def is_sqlite_unique_error(
    error: DatabaseConstraintError,
    *,
    columns: tuple[str, ...],
) -> bool:
    """按完整列名和列顺序识别已知唯一约束。"""
    driver = error.driver_exception

    if not isinstance(driver, sqlite3.IntegrityError) or not columns:
        return False

    code = getattr(driver, "sqlite_errorcode", None)

    if code != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
        return False

    expected = f"UNIQUE constraint failed: {', '.join(columns)}"

    return driver.args == (expected,)
