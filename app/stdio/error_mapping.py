"""将允许公开的领域错误转换为安全的 JSON-RPC 错误。"""

from app.credentials.errors import CredentialError
from app.errors.base import AppError
from app.errors.kinds import ErrorKind
from app.inference.errors import InferenceError
from app.model_provider.errors import (
    ModelError,
    ModelValidationError,
    ProviderError,
)
from app.stdio.codes import RpcCode
from app.stdio.protocol import RpcFailure
from app.stdio.responses import parameter_issues
from app.workspace.errors import WorkspaceError

type PublicError = (
    WorkspaceError
    | CredentialError
    | ProviderError
    | ModelError
    | InferenceError
)

_PUBLIC_ERRORS = (
    WorkspaceError,
    CredentialError,
    ProviderError,
    ModelError,
    InferenceError,
)


def application_error(
    error: AppError,
) -> RpcFailure | None:
    """只使用固定错误码和安全字段，禁止转发原始异常文本。"""
    if not isinstance(error, _PUBLIC_ERRORS):
        return None

    if error.kind is ErrorKind.INTERNAL:
        return None

    data: dict[str, object] = {
        "code": error.code,
        "kind": error.kind.value,
        "message": error.message,
    }

    if isinstance(error, ModelValidationError) and error.issues:
        data["issues"] = parameter_issues(error.issues)

    rpc_error = (
        RpcCode.INVALID_PARAMS
        if error.kind is ErrorKind.INVALID_ARGUMENT
        else RpcCode.APPLICATION_ERROR
    )

    return RpcFailure(
        error=rpc_error,
        data=data,
    )
