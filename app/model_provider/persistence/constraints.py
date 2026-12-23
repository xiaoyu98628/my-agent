"""识别供应商和模型单次写入触发的已知约束，未知错误保留原异常。"""

import sqlite3

from asyncpg.exceptions import ForeignKeyViolationError, RestrictViolationError, UniqueViolationError
from sqlalchemy.exc import IntegrityError

from app.model_provider.codes import ModelCode, ProviderCode
from app.storage.errors import DatabaseConstraintError


def _driver_error(error: DatabaseConstraintError) -> BaseException | None:
    cause = error.__cause__
    if not isinstance(cause, IntegrityError):
        return None

    try:
        return cause.driver_exception
    except ValueError:
        return None


def provider_constraint(error: DatabaseConstraintError, *, deleting: bool) -> ProviderCode | None:
    """区分凭据占用、校验后凭据被删除，以及模型仍引用供应商。"""
    driver = _driver_error(error)

    if isinstance(driver, sqlite3.IntegrityError):
        return _sqlite_constraint(driver, deleting)

    if isinstance(driver, UniqueViolationError | ForeignKeyViolationError | RestrictViolationError):
        key = (getattr(driver, "table_name", None), getattr(driver, "constraint_name", None))

        if isinstance(driver, UniqueViolationError):
            if not deleting and key == ("model_providers", "uq_model_providers_credential_id"):
                return ProviderCode.CREDENTIAL_IN_USE
        elif deleting and key == ("models", "fk_models_provider_id_model_providers_id"):
            return ProviderCode.IN_USE
        elif not deleting and key == ("model_providers", "fk_model_providers_credential_id_credentials_id"):
            return ProviderCode.CONFLICT

    return None


def _sqlite_constraint(driver: sqlite3.IntegrityError, deleting: bool) -> ProviderCode | None:
    code = getattr(driver, "sqlite_errorcode", None)
    if not deleting and code == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
        if driver.args == ("UNIQUE constraint failed: model_providers.credential_id",):
            return ProviderCode.CREDENTIAL_IN_USE

    # SQLite 不提供外键名。这里的事务只对供应商表执行一次写入。
    if code == sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY or (
        deleting and code == sqlite3.SQLITE_CONSTRAINT_TRIGGER and driver.args == ("FOREIGN KEY constraint failed",)
    ):
        return ProviderCode.IN_USE if deleting else ProviderCode.CONFLICT

    return None


def model_constraint(error: DatabaseConstraintError) -> ModelCode | None:
    """仅识别创建和替换模型配置时的供应商外键及远端标识唯一约束。"""
    driver = _driver_error(error)

    if isinstance(driver, sqlite3.IntegrityError):
        code = getattr(driver, "sqlite_errorcode", None)
        if code == sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY:
            return ModelCode.PROVIDER_NOT_FOUND
        if code == sqlite3.SQLITE_CONSTRAINT_UNIQUE and driver.args == (
            "UNIQUE constraint failed: models.provider_id, models.remote_model_id",
        ):
            return ModelCode.DUPLICATE

    if getattr(driver, "table_name", None) == "models":
        name = getattr(driver, "constraint_name", None)
        if isinstance(driver, ForeignKeyViolationError) and name == "fk_models_provider_id_model_providers_id":
            return ModelCode.PROVIDER_NOT_FOUND
        if isinstance(driver, UniqueViolationError) and name == "uq_models_provider_id_remote_model_id":
            return ModelCode.DUPLICATE

    return None
