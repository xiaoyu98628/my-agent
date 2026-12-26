"""验证清理完成、失败和重复取消时的异常优先级。"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import pytest

from app.runtime import resources
from app.runtime.resources import preserve_primary_error, wait_for_cleanup, wait_for_resource_cleanup
from tests.log_events import WarningEvent

pytestmark = pytest.mark.asyncio


async def test_generator_close_reports_resource_failure() -> None:
    """提前停止消费没有业务异常，aclose 必须报告资源释放失败。"""
    failure = OSError("close failed")

    @asynccontextmanager
    async def resource() -> AsyncGenerator[None]:
        try:
            yield
        finally:
            raise failure

    async def stream() -> AsyncGenerator[int]:
        async with preserve_primary_error(resource(), name="测试分片源"):
            yield 1

    chunks = stream()
    assert await anext(chunks) == 1
    with pytest.raises(OSError) as caught:
        await chunks.aclose()
    assert caught.value is failure


async def test_late_cancellation_during_generator_close_waits_for_cleanup() -> None:
    """生成器关闭期间的取消必须等清理完成后传回调用方。"""
    started = asyncio.Event()
    released: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    async def stream() -> AsyncGenerator[int]:
        try:
            yield 1
        except GeneratorExit as closing:
            started.set()
            await wait_for_cleanup(released, primary=closing)
            raise

    source = stream()
    assert await anext(source) == 1
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        task = group.create_task(source.aclose())
        try:
            await started.wait()
            task.cancel("late")
            await asyncio.sleep(0)
            assert not task.done() and not released.done()
        finally:
            if not released.done():
                released.set_result(None)
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
        assert caught.value.args == ("late",)


@pytest.mark.parametrize("failed", [False, True], ids=["normal-exit", "business-error"])
async def test_late_cancel_during_scope_exit_preserves_business_error(failed: bool) -> None:
    primary = ValueError("private-business")
    closing = asyncio.Event()
    release = asyncio.Event()

    @asynccontextmanager
    async def resource() -> AsyncGenerator[None]:
        try:
            yield
        finally:
            closing.set()
            await release.wait()

    async def run() -> None:
        async with preserve_primary_error(resource(), name="测试资源"):
            if failed:
                raise primary

    async with asyncio.timeout(3):
        task = asyncio.create_task(run())
        try:
            await closing.wait()
            task.cancel("private-cancel")
        finally:
            release.set()
            (result,) = await asyncio.gather(task, return_exceptions=True)

    if failed:
        assert result is primary
        assert primary.__context__ is None
        assert "private-cancel" not in str(getattr(primary, "__notes__", ()))
    else:
        assert task.cancelled()


async def test_slow_resource_cleanup_warns_once_and_rethrows_first_cancellation(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(resources, "DEFAULT_CLEANUP_WARNING_SECONDS", 0)
    future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    warning = WarningEvent("runtime.cleanup_slow.http_response")
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        waiter = group.create_task(wait_for_resource_cleanup(future, name="http_response"))
        try:
            with caplog.filtering(warning):
                await warning.received.wait()
            for message in ("first", "second"):
                waiter.cancel(message)
                await asyncio.sleep(0)
                assert not future.done() and not waiter.done()
        finally:
            if not future.done():
                future.set_result(None)
        with pytest.raises(asyncio.CancelledError) as caught:
            await waiter
    assert caught.value.args == ("first",)
    assert caplog.messages.count(warning.message) == 1


@pytest.mark.parametrize("failure", [False, True])
async def test_completed_cleanup_is_quiet_and_preserves_primary_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: bool
) -> None:
    monkeypatch.setattr(resources, "DEFAULT_CLEANUP_WARNING_SECONDS", 0)
    future: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    if failure:
        primary = ValueError("private-business")
        future.set_exception(OSError("private-cleanup"))
        with pytest.raises(ValueError) as caught:
            await wait_for_resource_cleanup(future, name="application", primary=primary)
        assert caught.value is primary
        assert "OSError" in str(primary.__notes__) and "private-" not in str(primary.__notes__)
    else:
        future.set_result(42)
        assert await wait_for_resource_cleanup(future, name="application") == 42
    await asyncio.sleep(0)
    assert "runtime.cleanup_slow" not in caplog.text and "private-" not in caplog.text


@pytest.mark.parametrize("primary_type", [ValueError, asyncio.CancelledError])
@pytest.mark.parametrize("cancel_cleanup", [False, True])
async def test_cleanup_keeps_primary_error(primary_type: type[BaseException], cancel_cleanup: bool) -> None:
    future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    if cancel_cleanup:
        future.cancel()
    else:
        future.set_exception(OSError("private-marker"))

    primary = primary_type("primary")
    with pytest.raises(primary_type) as caught:
        try:
            raise primary
        except BaseException as exc:
            await wait_for_cleanup(future, primary=exc)
            raise

    assert caught.value is primary
    assert primary.__context__ is None
    assert "private-marker" not in str(primary.__notes__)
    assert ("取消" if cancel_cleanup else "OSError") in str(primary.__notes__)


async def test_cleanup_error_without_primary_is_propagated() -> None:
    future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    error = OSError()
    future.set_exception(error)
    with pytest.raises(OSError) as caught:
        await wait_for_cleanup(future)
    assert caught.value is error


async def test_repeated_cancellation_waits_for_cleanup_failure() -> None:
    future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        waiting = tasks.create_task(wait_for_cleanup(future))
        # 先让等待协程启动，再分两轮发出取消，期间清理仍应继续。
        await asyncio.sleep(0)
        for reason in ("first", "second"):
            waiting.cancel(reason)
            await asyncio.sleep(0)
            assert not future.done()
            assert not waiting.done()

        future.set_exception(OSError("private-marker"))
        with pytest.raises(asyncio.CancelledError) as caught:
            await waiting
        assert caught.value.args == ("first",)
        assert "OSError" in str(caught.value.__notes__)
        assert "private-marker" not in str(caught.value.__notes__)
