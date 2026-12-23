"""识别删除凭据时由数据库拒绝的外键引用。"""

import sqlite3

from asyncpg.exceptions import ForeignKeyViolationError, RestrictViolationError
from sqlalchemy.exc import IntegrityError

from app.credentials.persistence.models import Credential
from app.storage.errors import DatabaseConstraintError


def is_credential_reference_error(error: DatabaseConstraintError) -> bool:
    """仅供单独删除凭据的事务使用，无法确认的约束错误交还调用方。"""
    cause = error.__cause__

    if not isinstance(cause, IntegrityError):
        return False

    try:
        driver = cause.driver_exception
    except ValueError:
        # 缺少原始驱动异常时无法确认外键，交还原数据库异常。
        return False

    if isinstance(driver, ForeignKeyViolationError | RestrictViolationError):
        table_name = getattr(driver, "table_name", None)
        constraint_name = getattr(driver, "constraint_name", None)

        if not table_name or not constraint_name:
            return False

        # PostgreSQL 报告的是引用方的表和约束，只识别直接指向凭据表的外键。
        table = Credential.metadata.tables.get(table_name)
        if table is None:
            return False

        return any(
            fk.name == constraint_name and fk.referred_table is Credential.__table__
            for fk in table.foreign_key_constraints
        )

    if isinstance(driver, sqlite3.IntegrityError):
        code = getattr(driver, "sqlite_errorcode", None)

        # SQLite 的 RESTRICT 可能通过内部触发器报错，
        # 不能仅凭触发器错误码判断。
        return code == sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY or (
            code == sqlite3.SQLITE_CONSTRAINT_TRIGGER and driver.args == ("FOREIGN KEY constraint failed",)
        )

    return False
