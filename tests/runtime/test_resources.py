"""验证清理完成、失败和重复取消时的异常优先级。"""

import asyncio

import pytest

from app.runtime.resources import wait_for_cleanup

pytestmark = pytest.mark.asyncio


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
