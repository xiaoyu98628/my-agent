"""公共错误码定义，由各模块声明具体枚举成员。"""

from enum import Enum

from app.errors.kinds import ErrorKind


class ErrorCode(Enum):
    """每个成员包含稳定标识、分类和固定的安全诊断说明。"""

    def __init__(
        self,
        code: str,
        kind: ErrorKind,
        message: str,
    ) -> None:
        self.code = code
        self.kind = kind
        self.message = message
