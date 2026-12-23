"""定义供应商配置错误码和固定诊断信息。"""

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
