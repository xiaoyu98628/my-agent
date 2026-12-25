"""识别供应商和模型配置操作产生的已知数据库约束。"""

from app.model_provider.codes import ModelCode, ProviderCode
from app.storage.constraints import (
    NamedConstraint,
    is_sqlite_foreign_key_error,
    is_sqlite_unique_error,
    named_constraint,
)
from app.storage.errors import DatabaseConstraintError


def provider_constraint(
    error: DatabaseConstraintError,
    *,
    deleting: bool,
) -> ProviderCode | None:
    """识别凭据引用冲突、凭据占用和供应商被模型引用。"""
    if is_sqlite_foreign_key_error(
        error,
        allow_restrict=deleting,
    ):
        return ProviderCode.IN_USE if deleting else ProviderCode.CONFLICT

    constraint = named_constraint(error)

    if deleting:
        match constraint:
            case NamedConstraint(
                kind="foreign_key" | "restrict",
                table="models",
                name="fk_models_provider_id_model_providers_id",
            ):
                return ProviderCode.IN_USE

            case _:
                return None

    if is_sqlite_unique_error(
        error,
        columns=("model_providers.credential_id",),
    ):
        return ProviderCode.CREDENTIAL_IN_USE

    match constraint:
        case NamedConstraint(
            kind="unique",
            table="model_providers",
            name="uq_model_providers_credential_id",
        ):
            return ProviderCode.CREDENTIAL_IN_USE

        case NamedConstraint(
            kind="foreign_key",
            table="model_providers",
            name="fk_model_providers_credential_id_credentials_id",
        ):
            return ProviderCode.CONFLICT

        case _:
            return None


def model_constraint(
    error: DatabaseConstraintError,
) -> ModelCode | None:
    """识别完整模型配置写入产生的供应商外键和唯一约束。"""
    if is_sqlite_foreign_key_error(error):
        return ModelCode.PROVIDER_NOT_FOUND

    if is_sqlite_unique_error(
        error,
        columns=("models.provider_id", "models.remote_model_id"),
    ):
        return ModelCode.DUPLICATE

    match named_constraint(error):
        case NamedConstraint(
            kind="foreign_key",
            table="models",
            name="fk_models_provider_id_model_providers_id",
        ):
            return ModelCode.PROVIDER_NOT_FOUND

        case NamedConstraint(
            kind="unique",
            table="models",
            name="uq_models_provider_id_remote_model_id",
        ):
            return ModelCode.DUPLICATE

        case _:
            return None
