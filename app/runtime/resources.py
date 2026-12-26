"""管理异步资源清理、取消传播和异常优先级。"""

import asyncio
import logging
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
)
from contextlib import AbstractAsyncContextManager, asynccontextmanager

_logger = logging.getLogger(__name__)

DEFAULT_CLEANUP_WARNING_SECONDS = 10.0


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

    except (Exception, asyncio.CancelledError) as cleanup:
        # 主动关闭生成器时，GeneratorExit 只表示停止消费，清理失败需交给调用方。
        if primary is None or cleanup is primary or isinstance(primary, GeneratorExit):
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

    # aclose() 会正常接收 GeneratorExit，不能让它掩盖清理异常或迟到的取消。
    primary = None if isinstance(primary, GeneratorExit) else primary

    # 有原始异常且清理成功时，由外层继续传播原异常。
    pending = primary if primary is not None else cancellation

    if pending is None:
        return future.result()

    if future.cancelled():
        pending.add_note("清理任务被取消")
        raise pending

    error = future.exception()

    if error is not None:
        if not isinstance(error, Exception) or isinstance(error, MemoryError):
            raise error

        if error is not pending:
            pending.add_note(f"清理失败（{type(error).__name__}）")

        raise pending

    if primary is None:
        raise pending

    return future.result()


async def wait_for_resource_cleanup[T](
    future: asyncio.Future[T],
    *,
    name: str,
    primary: BaseException | None = None,
) -> T:
    """等待资源清理，耗时过长时记录固定诊断事件。

    name 由业务代码提供固定资源名称，
    不允许使用请求内容、凭据或外部输入。
    """
    loop = asyncio.get_running_loop()

    def warn() -> None:
        if not future.done():
            _logger.warning(
                "runtime.cleanup_slow.%s",
                name,
            )

    warning = loop.call_later(
        DEFAULT_CLEANUP_WARNING_SECONDS,
        warn,
    )

    try:
        return await wait_for_cleanup(
            future,
            primary=primary,
        )

    finally:
        warning.cancel()


async def _acquire_in_thread[T](
    factory: Callable[[], T],
    release: Callable[[T], Awaitable[None]],
    *,
    name: str,
) -> T:
    """在线程中构造资源，取消时回收尚未交付的资源。"""
    worker = asyncio.create_task(
        asyncio.to_thread(factory),
        name=f"{name}.acquire",
    )

    try:
        # 取消等待动作时，工作任务仍负责接收线程返回的资源。
        await asyncio.wait((worker,))

    except asyncio.CancelledError as primary:

        async def finish() -> None:
            resource = await worker
            await release(resource)

        closing = asyncio.create_task(
            finish(),
            name=f"{name}.cleanup",
        )

        await wait_for_resource_cleanup(
            closing,
            name=name,
            primary=primary,
        )

        raise

    return worker.result()


@asynccontextmanager
async def open_in_thread[T](
    factory: Callable[[], T],
    abandon: Callable[[T], Awaitable[None]],
    *,
    manage: Callable[[T], AbstractAsyncContextManager[T]],
    name: str,
) -> AsyncGenerator[T]:
    """管理在线程中构造、允许跨任务关闭的资源。

    abandon 负责回收尚未成功进入上下文的资源。
    manage 负责进入成功后的完整生命周期。

    仅适用于不会主动抑制业务异常的资源上下文。
    """
    resource = await _acquire_in_thread(
        factory,
        abandon,
        name=name,
    )

    async def discard() -> None:
        await abandon(resource)

    try:
        scope = manage(resource)
        value = await scope.__aenter__()

    except BaseException as exc:
        # 进入上下文失败时，Python 不会自动调用 __aexit__。
        # 此时资源已经构造完成，需要由当前持有者主动回收。
        closing = asyncio.create_task(
            discard(),
            name=f"{name}.discard",
        )

        await wait_for_cleanup(
            closing,
            primary=exc,
        )

        raise

    primary: BaseException | None = None

    async def finish() -> None:
        if primary is None:
            await scope.__aexit__(None, None, None)
        else:
            await scope.__aexit__(
                type(primary),
                primary,
                primary.__traceback__,
            )

    try:
        yield value

    except BaseException as exc:
        primary = exc
        raise

    finally:
        # 应用入口统一记录慢退出，这里保护实际的资源释放操作。
        closing = asyncio.create_task(
            finish(),
            name=f"{name}.close",
        )

        await wait_for_cleanup(
            closing,
            primary=primary,
        )
