"""为 ORM 和 Alembic 提供统一的方言限定检查约束。"""

from typing import Literal

from sqlalchemy import CheckConstraint

DDL_DIALECT_KEY = "ddl_dialect"


def dialect_check(
    sql: str,
    *,
    name: str,
    dialect: Literal["sqlite", "postgresql"],
) -> CheckConstraint:
    """限制建表时的目标方言，并为 Alembic 生成迁移保留同一条件。"""
    return CheckConstraint(
        sql,
        name=name,
        info={DDL_DIALECT_KEY: dialect},
    ).ddl_if(dialect=dialect)
