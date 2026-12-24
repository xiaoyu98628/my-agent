"""定义供应商和模型配置错误码和固定诊断信息。"""

from app.errors.codes import ErrorCode
from app.errors.kinds import ErrorKind


class ProviderCode(ErrorCode):
    """供应商连接、认证和配置变更错误。"""

    INVALID = "provider.invalid", ErrorKind.INVALID_ARGUMENT, "供应商配置或参数无效"
    URL = "provider.url", ErrorKind.INVALID_ARGUMENT, "供应商 API 基础地址无效"
    AUTH = "provider.auth", ErrorKind.INVALID_ARGUMENT, "认证方式、凭据和启用状态不匹配"
    NOT_FOUND = "provider.not_found", ErrorKind.NOT_FOUND, "供应商不存在"
    CONFLICT = "provider.conflict", ErrorKind.CONFLICT, "供应商或关联凭据已发生变化"
    CREDENTIAL_IN_USE = "provider.credential_in_use", ErrorKind.CONFLICT, "凭据已被其他供应商占用"
    IN_USE = "provider.in_use", ErrorKind.CONFLICT, "供应商仍被模型引用"
    CREDENTIAL_NOT_FOUND = (
        "provider.credential_not_found",
        ErrorKind.NOT_FOUND,
        "关联的凭据不存在",
    )
    CREDENTIAL_KIND_MISMATCH = (
        "provider.credential_kind_mismatch",
        ErrorKind.FAILED_PRECONDITION,
        "供应商需要 API 密钥类型的凭据",
    )


class ModelCode(ErrorCode):
    """模型配置、供应商关联和并发修改错误。"""

    INVALID = "model.invalid", ErrorKind.INVALID_ARGUMENT, "模型配置或参数无效"
    PARAMETERS = "model.parameters", ErrorKind.INVALID_ARGUMENT, "调用参数与模型能力或输出上限冲突"
    NOT_FOUND = "model.not_found", ErrorKind.NOT_FOUND, "模型不存在"
    PROVIDER_NOT_FOUND = "model.provider_not_found", ErrorKind.NOT_FOUND, "关联的供应商不存在"
    DUPLICATE = "model.duplicate", ErrorKind.CONFLICT, "同一供应商下的远端模型标识已存在"
    CONFLICT = "model.conflict", ErrorKind.CONFLICT, "模型或关联供应商已发生变化"
    DISABLED = "model.disabled", ErrorKind.FAILED_PRECONDITION, "模型已停用"
    PROVIDER_DISABLED = "model.provider_disabled", ErrorKind.FAILED_PRECONDITION, "关联供应商已停用"
