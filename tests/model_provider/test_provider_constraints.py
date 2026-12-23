"""使用 asyncpg 公开错误字段验证供应商约束映射，不连接外部数据库。"""

import pytest
from asyncpg.exceptions import PostgresError
from sqlalchemy.exc import IntegrityError

from app.model_provider.codes import ProviderCode
from app.model_provider.persistence.constraints import provider_constraint
from app.storage.codes import DatabaseCode
from app.storage.errors import DatabaseConstraintError

_UNIQUE = "uq_model_providers_credential_id"
_MODEL_FK = "fk_models_provider_id_model_providers_id"
_CREDENTIAL_FK = "fk_model_providers_credential_id_credentials_id"


@pytest.mark.parametrize(
    ("state", "table", "constraint", "deleting", "expected"),
    [
        ("23505", "model_providers", _UNIQUE, False, ProviderCode.CREDENTIAL_IN_USE),
        ("23503", "model_providers", _CREDENTIAL_FK, False, ProviderCode.CONFLICT),
        ("23503", "models", _MODEL_FK, True, ProviderCode.IN_USE),
        ("23001", "models", _MODEL_FK, True, ProviderCode.IN_USE),
        ("23503", "models", _MODEL_FK, False, None),
        ("23505", "model_providers", "pk_model_providers", False, None),
        ("23505", "model_providers", _CREDENTIAL_FK, False, None),
        ("23505", "other", _UNIQUE, False, None),
        ("23514", "model_providers", _UNIQUE, False, None),
    ],
)
def test_postgres_constraint(
    state: str, table: str, constraint: str, deleting: bool, expected: ProviderCode | None
) -> None:
    driver = PostgresError.new({"C": state, "M": "constraint violation", "t": table, "n": constraint})
    error = DatabaseConstraintError(DatabaseCode.CONSTRAINT_VIOLATION)
    error.__cause__ = IntegrityError(None, None, driver)
    assert provider_constraint(error, deleting=deleting) is expected
