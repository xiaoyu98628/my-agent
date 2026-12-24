"""识别单独删除凭据时由数据库拒绝的外键引用。"""

from asyncpg.exceptions import ForeignKeyViolationError, RestrictViolationError

from app.credentials.persistence.models import Credential
from app.storage.constraints import constraint_driver_error, is_sqlite_foreign_key_error
from app.storage.errors import DatabaseConstraintError


def is_credential_reference_error(error: DatabaseConstraintError) -> bool:
    """只识别直接指向凭据表的外键，未知约束保留原始错误。"""
    driver = constraint_driver_error(error)

    if is_sqlite_foreign_key_error(driver, allow_restrict=True):
        return True

    if not isinstance(driver, ForeignKeyViolationError | RestrictViolationError):
        return False

    # PostgreSQL 报告引用方的表和约束。通过已注册的外键确认目标表。
    table_name = getattr(driver, "table_name", None)
    constraint_name = getattr(driver, "constraint_name", None)

    if not table_name or not constraint_name:
        return False

    table = Credential.metadata.tables.get(table_name)

    if table is None:
        return False

    return any(
        fk.name == constraint_name and fk.referred_table is Credential.__table__ for fk in table.foreign_key_constraints
    )
