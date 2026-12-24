"""管理异步资源清理、取消传播和异常优先级。"""

import asyncio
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


async def wait_for_cleanup[T](
    future: asyncio.Future[T],
    *,
    primary: BaseException | None = None,
) -> T:
    """等待已启动的清理完成，再传播取消。若调用方正在处理异常，优先保留原异常。"""
    cancellation: asyncio.CancelledError | None = None

    while not future.done():
        try:
            # wait 只取消等待动作，避免把宿主的取消再次传递给正在清理的任务。
            await asyncio.wait((future,))
        except asyncio.CancelledError as exc:
            if cancellation is None:
                cancellation = exc

    if cancellation is not None and primary is None:
        if not future.cancelled() and (error := future.exception()) is not None:
            cancellation.add_note(f"清理失败（{type(error).__name__}）")

        raise cancellation

    return future.result()
