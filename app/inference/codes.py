"""定义模型调用错误码。"""

from app.errors.codes import ErrorCode
from app.errors.kinds import ErrorKind


class InferenceCode(ErrorCode):
    """模型请求、供应商和响应错误。"""

    INVALID = "inference.invalid", ErrorKind.INVALID_ARGUMENT, "模型请求无效"
    UNSUPPORTED = "inference.unsupported", ErrorKind.UNSUPPORTED, "模型或协议不支持该调用"
    AUTH = "inference.auth", ErrorKind.UNAUTHENTICATED, "供应商认证失败"
    DENIED = "inference.denied", ErrorKind.PERMISSION_DENIED, "供应商拒绝访问"
    LIMIT = "inference.limit", ErrorKind.RESOURCE_EXHAUSTED, "供应商限流或额度不足"
    TIMEOUT = "inference.timeout", ErrorKind.TIMEOUT, "模型请求超时"
    UNAVAILABLE = "inference.unavailable", ErrorKind.UNAVAILABLE, "模型服务不可用"
    INCOMPLETE = "inference.incomplete", ErrorKind.FAILED_PRECONDITION, "模型输出不完整"
    REFUSED = "inference.refused", ErrorKind.FAILED_PRECONDITION, "模型拒绝生成内容"
    RESPONSE = "inference.response", ErrorKind.UNAVAILABLE, "模型响应无效"
