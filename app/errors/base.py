"""定义应用异常及内部上下文，独立于通信和日志。"""

from typing import ClassVar

from app.errors.codes import ErrorCode
from app.errors.kinds import ErrorKind


class AppError[TCode: ErrorCode](Exception):
    """message 仅返回固定说明，detail 会作为异常文本。"""

    code_type: ClassVar[type[ErrorCode]] = ErrorCode

    def __init__(self, error: TCode, *, detail: str | None = None) -> None:
        if not isinstance(error, self.code_type):
            raise TypeError(f"{type(self).__name__} 需要 {self.code_type.__name__}")

        self.error = error
        super().__init__(error.message if detail is None else detail)

    @property
    def code(self) -> str:
        """返回稳定错误标识。"""
        return self.error.code

    @property
    def kind(self) -> ErrorKind:
        """返回通用错误分类。"""
        return self.error.kind

    @property
    def message(self) -> str:
        """返回固定诊断说明。"""
        return self.error.message
