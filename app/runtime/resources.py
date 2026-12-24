"""管理异步上下文退出时的异常优先级。"""

from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager


@asynccontextmanager
async def preserve_primary_error[T](
    scope: AbstractAsyncContextManager[T],
    *,
    name: str,
) -> AsyncGenerator[T]:
    """适用于不会主动抑制业务异常的资源。已有异常时只附加清理错误的类型。"""
    primary: BaseException | None = None

    try:
        async with scope as resource:
            try:
                yield resource

            except BaseException as exc:
                primary = exc
                raise

    except Exception as cleanup:
        if primary is None or cleanup is primary:
            raise

        primary.add_note(f"{name}清理失败（{type(cleanup).__name__}）")

    else:
        return

    # 在 except 外恢复原异常，避免把清理错误挂到原始异常链上。
    raise primary
