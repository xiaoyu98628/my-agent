"""为业务入口绑定类型、版本校验和领域异常。"""

from collections.abc import Callable

from app.versioning import is_valid_revision

# 仅限制新写入的显示名称，保留历史记录的读取能力。
MAX_DISPLAY_NAME_CHARS = 256


def make_type_check[T](
    expected: type[T],
    error: Callable[[], Exception],
) -> Callable[[T], None]:
    """保留静态参数类型，运行时只在校验失败时构造领域异常。"""

    def check(value: T) -> None:
        if not isinstance(value, expected):
            raise error()

    return check


def make_revision_check(
    error: Callable[[], Exception],
) -> Callable[[int], None]:
    """统一检查 BIGINT 版本范围，保留各领域的错误码。"""

    def check(value: int) -> None:
        if not is_valid_revision(value):
            raise error()

    return check
