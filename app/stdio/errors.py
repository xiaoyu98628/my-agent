"""定义会中断 stdio 服务的传输异常。"""

from app.errors.base import AppError
from app.stdio.codes import StdioCode


class StdioError(AppError[StdioCode]):
    """标准流无法继续可靠地收发消息。"""

    code_type = StdioCode


class MessageTooLargeError(StdioError, ValueError):
    """输入超限，当前行可能尚未读完。"""

    def __init__(self) -> None:
        super().__init__(StdioCode.LINE_TOO_LARGE)
