"""用 asyncpg 的公开字段验证模型约束映射，不连接外部数据库。"""

import pytest
from asyncpg.exceptions import PostgresError
from sqlalchemy.exc import IntegrityError

from app.model_provider.codes import ModelCode
from app.model_provider.persistence.constraints import model_constraint
from app.storage.codes import DatabaseCode
from app.storage.errors import DatabaseConstraintError

_UNIQUE = "uq_models_provider_id_remote_model_id"
_FK = "fk_models_provider_id_model_providers_id"


@pytest.mark.parametrize(
    ("state", "table", "name", "expected"),
    [
        ("23505", "models", _UNIQUE, ModelCode.DUPLICATE),
        ("23503", "models", _FK, ModelCode.PROVIDER_NOT_FOUND),
        ("23505", "models", "pk_models", None),
        ("23503", "models", "other", None),
        ("23503", "other", _FK, None),
        ("23505", "other", _UNIQUE, None),
        ("23505", "models", _FK, None),
        ("23514", "models", _UNIQUE, None),
    ],
)
def test_model_constraint(state: str, table: str, name: str, expected: ModelCode | None) -> None:
    driver = PostgresError.new({"C": state, "M": "constraint violation", "t": table, "n": name})
    error = DatabaseConstraintError(DatabaseCode.CONSTRAINT_VIOLATION)
    error.__cause__ = IntegrityError(None, None, driver)
    assert model_constraint(error) is expected
