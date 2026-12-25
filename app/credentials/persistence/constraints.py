"""识别删除凭据时产生的直接外键引用冲突。"""

from app.credentials.persistence.models import Credential
from app.storage.constraints import (
    is_sqlite_foreign_key_error,
    named_constraint,
)
from app.storage.errors import DatabaseConstraintError


def is_credential_reference_error(
    error: DatabaseConstraintError,
) -> bool:
    """只识别明确引用凭据表的外键，未知约束交给上层处理。"""
    if is_sqlite_foreign_key_error(
        error,
        allow_restrict=True,
    ):
        return True

    constraint = named_constraint(error)

    if constraint is None:
        return False

    if constraint.kind not in ("foreign_key", "restrict"):
        return False

    table = Credential.metadata.tables.get(constraint.table)

    if table is None:
        return False

    return any(
        fk.name == constraint.name
        and fk.referred_table is Credential.__table__
        for fk in table.foreign_key_constraints
    )
