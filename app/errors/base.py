"""定义应用异常及内部上下文，独立于通信和日志。"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import ClassVar

from app.errors.codes import ErrorCode
from app.errors.kinds import ErrorKind

type ErrorParam = str | int | float | bool


class AppError[TCode: ErrorCode](Exception):
    """仅枚举中的固定信息可供诊断。detail 和 params 不自动输出。"""

    code_type: ClassVar[type[ErrorCode]] = ErrorCode

    def __init__(
        self,
        error: TCode,
        *,
        params: Mapping[str, ErrorParam] | None = None,
        detail: str | None = None,
    ) -> None:
        if not isinstance(error, self.code_type):
            raise TypeError(f"{type(self).__name__} 需要 {self.code_type.__name__}")

        self.error = error

        self.params: Mapping[str, ErrorParam] = MappingProxyType(dict(params or {}))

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
