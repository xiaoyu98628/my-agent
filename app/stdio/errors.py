"""定义允许通过 JSON-RPC 返回给客户端的错误。"""

from enum import Enum


class RpcError(Enum):
    """固定错误码与公开消息的对应关系。"""

    PARSE_ERROR = -32700, "Parse error"
    INVALID_REQUEST = -32600, "Invalid Request"
    METHOD_NOT_FOUND = -32601, "Method not found"
    INVALID_PARAMS = -32602, "Invalid params"
    INTERNAL_ERROR = -32603, "Internal error"

    def __init__(self, code: int, message: str) -> None:
        self.code = code
        self.message = message
