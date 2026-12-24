"""识别数据库驱动能够确认的约束信息，业务含义由调用方判断。"""

import sqlite3

from sqlalchemy.exc import IntegrityError

from app.storage.errors import DatabaseConstraintError


def constraint_driver_error(
    error: DatabaseConstraintError,
) -> BaseException | None:
    """从事务异常链获取原始驱动错误，无法确认时返回 None。"""
    cause = error.__cause__

    if not isinstance(cause, IntegrityError):
        return None

    try:
        return cause.driver_exception
    except ValueError:
        return None


def is_sqlite_foreign_key_error(
    driver: BaseException | None,
    *,
    allow_restrict: bool = False,
) -> bool:
    """仅在删除受引用记录时允许识别 SQLite 的 RESTRICT 触发器。"""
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
    driver: BaseException | None,
    *,
    columns: tuple[str, ...],
) -> bool:
    """按完整列名和列顺序匹配已知唯一约束，排除主键及其他约束。"""
    if not isinstance(driver, sqlite3.IntegrityError) or not columns:
        return False

    code = getattr(driver, "sqlite_errorcode", None)

    if code != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
        return False

    expected = f"UNIQUE constraint failed: {', '.join(columns)}"

    return driver.args == (expected,)
