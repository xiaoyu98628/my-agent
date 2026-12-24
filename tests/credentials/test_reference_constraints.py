"""验证 PostgreSQL 删除凭据时按引用表和外键识别冲突，无需连接真实数据库。"""

import pytest
from asyncpg.exceptions import PostgresError
from sqlalchemy import Column, ForeignKey, Table, Uuid
from sqlalchemy.exc import IntegrityError

from app.bootstrap.model_registry import load_model_metadata
from app.credentials.persistence.constraints import is_credential_reference_error
from app.storage.codes import DatabaseCode
from app.storage.errors import DatabaseConstraintError


def _constraint_error(state: str, table: str | None, name: str | None) -> DatabaseConstraintError:
    # 使用 asyncpg 的错误字段构造驱动异常，保留 SQLAlchemy 和应用的异常链。
    fields = {"C": state, "M": "constraint violation"}
    if table is not None:
        fields["t"] = table
    if name is not None:
        fields["n"] = name
    error = DatabaseConstraintError(DatabaseCode.CONSTRAINT_VIOLATION)
    error.__cause__ = IntegrityError(None, None, PostgresError.new(fields))
    return error


@pytest.mark.parametrize("state", ["23503", "23001"], ids=["foreign-key", "restrict"])
def test_direct_credential_references_from_multiple_tables(state: str) -> None:
    metadata = load_model_metadata()
    # 第二个引用方使用不同的列名和约束名，避免识别逻辑依赖供应商或命名规则。
    other = Table(
        "extra_usage",
        metadata,
        Column("ref", Uuid, ForeignKey("credentials.id", name="extra_ref", ondelete="RESTRICT")),
    )
    try:
        for table in (metadata.tables["model_providers"], other):
            (fk,) = table.foreign_key_constraints
            assert isinstance(fk.name, str)
            assert is_credential_reference_error(_constraint_error(state, table.name, fk.name))
    finally:
        metadata.remove(other)


def test_only_the_matching_foreign_key_on_a_shared_table_is_a_credential_reference() -> None:
    metadata = load_model_metadata()
    usage = Table(
        "shared_usage",
        metadata,
        Column("credential_id", Uuid, ForeignKey("credentials.id", name="credential_ref")),
        Column("provider_id", Uuid, ForeignKey("model_providers.id", name="provider_ref")),
    )
    try:
        # 同一张表可以引用多个目标，约束名称和引用目标必须在同一条外键上匹配。
        assert is_credential_reference_error(_constraint_error("23503", usage.name, "credential_ref"))
        assert not is_credential_reference_error(_constraint_error("23503", usage.name, "provider_ref"))
    finally:
        metadata.remove(usage)


def test_unconfirmed_or_unrelated_constraints_are_not_credential_references() -> None:
    metadata = load_model_metadata()
    (reference,) = metadata.tables["model_providers"].foreign_key_constraints
    (unrelated,) = metadata.tables["models"].foreign_key_constraints
    assert isinstance(reference.name, str)
    assert isinstance(unrelated.name, str)

    for table, name in [
        ("models", unrelated.name),
        ("models", reference.name),
        ("model_providers", "unknown"),
        ("unknown", reference.name),
        (None, reference.name),
        ("model_providers", None),
    ]:
        assert not is_credential_reference_error(_constraint_error("23503", table, name)), (table, name)

    # 唯一约束错误即使携带相同的表名和约束名，也不能转成“凭据使用中”。
    assert not is_credential_reference_error(_constraint_error("23505", "model_providers", reference.name))
