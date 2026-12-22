"""分别定义 stdio 内部诊断码和 JSON-RPC 公开协议码。"""

from enum import Enum, unique

from app.errors.codes import ErrorCode
from app.errors.kinds import ErrorKind


@unique
class StdioCode(ErrorCode):
    """供内部日志和异常使用，不直接写入协议响应。"""

    LINE_TOO_LARGE = (
        "stdio.line_too_large",
        ErrorKind.RESOURCE_EXHAUSTED,
        "输入单行消息超过大小限制",
    )

    READ_FAILED = (
        "stdio.read_failed",
        ErrorKind.UNAVAILABLE,
        "读取标准输入失败",
    )

    WRITE_FAILED = (
        "stdio.write_failed",
        ErrorKind.UNAVAILABLE,
        "写入或刷新标准输出失败",
    )

    OUTPUT_CLOSED = (
        "stdio.output_closed",
        ErrorKind.UNAVAILABLE,
        "标准输出管道已断开",
    )

    REQUEST_FAILED = (
        "stdio.request_failed",
        ErrorKind.INTERNAL,
        "请求处理失败",
    )

    ENCODE_FAILED = (
        "stdio.encode_failed",
        ErrorKind.INTERNAL,
        "响应无法编码为 JSON",
    )


@unique
class RpcCode(Enum):
    """允许通过 JSON-RPC 返回的整数错误码及固定公开消息。"""

    PARSE_ERROR = -32700, "Parse error"

    INVALID_REQUEST = -32600, "Invalid Request"

    METHOD_NOT_FOUND = -32601, "Method not found"

    INVALID_PARAMS = -32602, "Invalid params"

    INTERNAL_ERROR = -32603, "Internal error"

    def __init__(
        self,
        code: int,
        message: str,
    ) -> None:
        self.code = code
        self.message = message
