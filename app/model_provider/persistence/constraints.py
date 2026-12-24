"""识别供应商和模型单次写入触发的约束，未知错误保留原异常。"""

from asyncpg.exceptions import ForeignKeyViolationError, RestrictViolationError, UniqueViolationError

from app.model_provider.codes import ModelCode, ProviderCode
from app.storage.constraints import constraint_driver_error, is_sqlite_foreign_key_error, is_sqlite_unique_error
from app.storage.errors import DatabaseConstraintError


def provider_constraint(error: DatabaseConstraintError, *, deleting: bool) -> ProviderCode | None:
    """区分凭据占用、检查后凭据被删除，以及模型仍引用供应商。"""
    driver = constraint_driver_error(error)

    # SQLite 不提供外键名，只有删除操作会触发模型对供应商的 RESTRICT。
    if is_sqlite_foreign_key_error(driver, allow_restrict=deleting):
        return ProviderCode.IN_USE if deleting else ProviderCode.CONFLICT

    table = getattr(driver, "table_name", None)
    name = getattr(driver, "constraint_name", None)

    if deleting:
        if (
            isinstance(driver, ForeignKeyViolationError | RestrictViolationError)
            and table == "models"
            and name == "fk_models_provider_id_model_providers_id"
        ):
            return ProviderCode.IN_USE

        return None

    if is_sqlite_unique_error(driver, columns=("model_providers.credential_id",)):
        return ProviderCode.CREDENTIAL_IN_USE

    if table != "model_providers":
        return None

    if isinstance(driver, UniqueViolationError) and name == "uq_model_providers_credential_id":
        return ProviderCode.CREDENTIAL_IN_USE

    if isinstance(driver, ForeignKeyViolationError) and name == "fk_model_providers_credential_id_credentials_id":
        return ProviderCode.CONFLICT

    return None


def model_constraint(error: DatabaseConstraintError) -> ModelCode | None:
    """仅识别完整写入模型配置时的供应商外键和远端标识唯一约束。"""
    driver = constraint_driver_error(error)

    if is_sqlite_foreign_key_error(driver):
        return ModelCode.PROVIDER_NOT_FOUND

    if is_sqlite_unique_error(driver, columns=("models.provider_id", "models.remote_model_id")):
        return ModelCode.DUPLICATE

    if getattr(driver, "table_name", None) != "models":
        return None

    name = getattr(driver, "constraint_name", None)

    if isinstance(driver, ForeignKeyViolationError) and name == "fk_models_provider_id_model_providers_id":
        return ModelCode.PROVIDER_NOT_FOUND

    if isinstance(driver, UniqueViolationError) and name == "uq_models_provider_id_remote_model_id":
        return ModelCode.DUPLICATE

    return None
