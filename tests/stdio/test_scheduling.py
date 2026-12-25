"""通过受控异步处理器验证并发、取消、背压、异常传播和关闭顺序。"""

import asyncio
import json
from collections.abc import Callable
from contextvars import Context
from io import BytesIO

import pytest

from app.runtime.resources import DEFAULT_CLEANUP_WARNING_SECONDS, wait_for_resource_cleanup
from app.stdio import scheduler
from app.stdio.codes import RpcCode, StdioCode
from app.stdio.errors import StdioError
from app.stdio.protocol import Request, RequestId, Result
from app.stdio.scheduler import Limits, Scheduler
from app.stdio.server import serve
from app.stdio.transport import StreamTransport
from tests.log_events import WarningEvent
from tests.stdio.duplex import Duplex, cancel_line, request_line

pytestmark = pytest.mark.asyncio


def _track_timers(
    monkeypatch: pytest.MonkeyPatch,
    seconds: float,
    *,
    registered: asyncio.Event | None = None,
) -> list[asyncio.TimerHandle]:
    timers: list[asyncio.TimerHandle] = []
    loop = asyncio.get_running_loop()
    call_later = loop.call_later

    def track_timer(
        delay: float, callback: Callable[..., object], *args: object, context: Context | None = None
    ) -> asyncio.TimerHandle:
        timer = call_later(delay, callback, *args, context=context)
        if delay == seconds:
            timers.append(timer)
            if registered is not None:
                registered.set()
        return timer

    monkeypatch.setattr(loop, "call_later", track_timer)
    return timers


async def test_cancel_releases_both_request_and_resource_warning_timers(monkeypatch: pytest.MonkeyPatch) -> None:
    """请求取消与底层资源释放各有一个告警计时器，重复取消不能重置计时或打断清理。"""
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    async def handle(request: Request) -> Result:
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await wait_for_resource_cleanup(release, name="http_response")
        return {}

    owner = Scheduler(handle, Limits())
    async with asyncio.timeout(3):
        try:
            assert owner.start(Request(method="wait", params={}, request_id=1, notification=False))
            await started.wait()
            timers = _track_timers(monkeypatch, DEFAULT_CLEANUP_WARNING_SECONDS)
            owner.cancel(1)
            assert len(timers) == 1
            await cleaning.wait()
            owner.cancel(1)
            owner.cancel_all()
            assert len(timers) == 2 and all(not timer.cancelled() for timer in timers)
            assert not release.done() and not owner.take_ready()

            release.set_result(None)
            await asyncio.wait(owner.tasks)
            assert owner.take_ready() == [(1, RpcCode.CANCELLED)]
            assert len(timers) == 2 and all(timer.cancelled() for timer in timers)
        finally:
            if not release.done():
                release.set_result(None)
            await owner.close()


async def test_slow_cancel_warns_once_without_interrupting_cleanup(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(scheduler, "DEFAULT_CLEANUP_WARNING_SECONDS", 0)
    started, cleaning, release, finished = (asyncio.Event() for _ in range(4))
    transport = Duplex()
    warning = WarningEvent("stdio.request_cleanup_slow")

    async def handle(request: Request) -> Result:
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            finished.set()
        return {}

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(serve(transport, handler=handle))
        await transport.input.put(request_line("private-id", secret="private-value"))
        await started.wait()
        try:
            with caplog.filtering(warning):
                await transport.input.put(cancel_line("private-id"))
                await cleaning.wait()
                await transport.input.put(cancel_line("private-id"))
                await warning.received.wait()
            assert transport.output.empty() and not finished.is_set()
        finally:
            release.set()
        assert (await transport.receive())["error"] == {"code": -32002, "message": "Request cancelled"}
        await transport.input.put(b"")

    assert finished.is_set() and transport.output.empty()
    assert caplog.messages.count(warning.message) == 1
    assert "private-" not in caplog.text


@pytest.mark.parametrize("uid", [0, None, "", "a"])
async def test_full_connection_still_accepts_cancellation(uid: RequestId) -> None:
    transport = Duplex()
    started: list[RequestId] = []
    cleaned = asyncio.Event()

    async def handle(request: Request) -> Result:
        started.append(request.request_id)
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()
        return {}

    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        task = group.create_task(serve(transport, handler=handle, limits=Limits(max_in_flight=1)))
        await transport.input.put(request_line(uid))
        await transport.input.put(cancel_line(False))
        await transport.input.put(cancel_line("unknown"))
        await transport.input.put(request_line(23))
        assert await transport.receive() == {
            "jsonrpc": "2.0",
            "id": 23,
            "error": {"code": -32001, "message": "Server busy"},
        }
        assert not cleaned.is_set()
        await transport.input.put(cancel_line(uid))
        await transport.input.put(cancel_line(uid))
        assert await transport.receive() == {
            "jsonrpc": "2.0",
            "id": uid,
            "error": {"code": -32002, "message": "Request cancelled"},
        }
        assert cleaned.is_set() and not task.done()
        await transport.input.put(b"")

    assert started == [uid]
    assert transport.output.empty()


async def test_fast_request_overtakes_slow_and_duplicate_does_not_replace_it() -> None:
    transport = Duplex()
    release = asyncio.Event()
    calls = []

    async def handle(request: Request) -> Result:
        calls.append(request.request_id)
        if request.method == "wait":
            await release.wait()
        return {"done": True}

    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        group.create_task(serve(transport, handler=handle))
        await transport.input.put(request_line(1))
        await transport.input.put(request_line(1, "duplicate"))
        await transport.input.put(request_line("1", "fast"))
        duplicate = await transport.receive()
        assert duplicate["id"] is None and duplicate["error"] == {"code": -32600, "message": "Invalid Request"}
        assert (await transport.receive())["id"] == "1"
        release.set()
        assert (await transport.receive())["id"] == 1

        await transport.input.put(request_line(1, "reuse"))
        assert (await transport.receive())["id"] == 1
        await transport.input.put(b"")

    assert calls == [1, "1", 1]
    assert transport.output.empty()


async def test_cancel_before_start_still_completes_once() -> None:
    async def handle(request: Request) -> Result:
        pytest.fail("尚未开始的请求不应执行")

    scheduler = Scheduler(handle, Limits())
    try:
        assert scheduler.start(Request(method="wait", params={}, request_id=0, notification=False))
        scheduler.cancel(0)
        scheduler.cancel(0)
        await asyncio.wait(scheduler.tasks)
        assert scheduler.take_ready() == [(0, RpcCode.CANCELLED)]
        assert scheduler.take_ready() == []
    finally:
        await scheduler.close()


async def test_handler_timeout_is_distinct_from_application_timeout(caplog: pytest.LogCaptureFixture) -> None:
    async def handle(request: Request) -> Result:
        if request.method == "backend":
            raise TimeoutError("private-detail")
        await asyncio.Event().wait()
        return {}

    reader = BytesIO(request_line(1) + request_line(2, "backend"))
    writer = BytesIO()
    async with asyncio.timeout(3):
        await serve(StreamTransport(reader, writer), handler=handle, limits=Limits(request_timeout=0.03))

    results = [json.loads(line) for line in writer.getvalue().splitlines()]
    assert {r["id"]: r["error"]["code"] for r in results} == {1: -32003, 2: -32603}
    assert "private-detail" not in caplog.text


@pytest.mark.parametrize("stop", [b"", request_line(9, "system.shutdown")])
async def test_stop_grace_expires_and_cleanup_precedes_ack(stop: bytes) -> None:
    transport = Duplex()
    cleaned = asyncio.Event()

    async def handle(request: Request) -> Result:
        assert request.request_id == 1
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()
        return {}

    await transport.input.put(request_line(1))
    await transport.input.put(stop)
    await transport.input.put(request_line(2))
    async with asyncio.timeout(3):
        await serve(transport, handler=handle, limits=Limits(max_in_flight=1, drain_timeout=0.03))
    assert cleaned.is_set()
    assert (await transport.receive())["error"] == {"code": -32002, "message": "Request cancelled"}
    if stop:
        assert await transport.receive() == {"jsonrpc": "2.0", "id": 9, "result": {}}
    assert transport.output.empty()
    assert transport.input.qsize() == 1


@pytest.mark.parametrize("trailing", [request_line(3, "system.shutdown"), b""], ids=["second-shutdown", "eof"])
async def test_shutdown_keeps_first_ack_and_one_grace_timer(trailing: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    """排空期间停止读取，后续关闭或 EOF 不能替换首次确认，也不能重置宽限期。"""
    transport = Duplex()
    limits = Limits(drain_timeout=17.0)
    draining = asyncio.Event()

    async def handle(request: Request) -> Result:
        assert request.request_id == 1
        # 让首个请求跨过关闭边界，避免空闲连接直接退出掩盖排空期间的额外读取。
        await draining.wait()
        return {"finished": True}

    await transport.input.put(request_line(1))
    await transport.input.put(request_line(2, "system.shutdown"))
    await transport.input.put(trailing)
    async with asyncio.timeout(3):
        with monkeypatch.context() as patch:
            timers = _track_timers(patch, limits.drain_timeout, registered=draining)
            await serve(transport, handler=handle, limits=limits)

    assert len(timers) == 1 and timers[0].cancelled()
    assert transport.input.get_nowait() == trailing
    assert transport.output.qsize() == 2
    assert await transport.receive() == {"jsonrpc": "2.0", "id": 1, "result": {"finished": True}}
    assert await transport.receive() == {"jsonrpc": "2.0", "id": 2, "result": {}}


async def test_control_messages_never_reach_dispatch() -> None:
    async def handle(request: Request) -> Result:
        pytest.fail("控制消息不能进入业务路由")

    reader = BytesIO(
        request_line(2, "request.cancel", id=12)
        + request_line(3, "system.shutdown", invalid=True)
        + b'{"jsonrpc":"2.0","method":"request.cancel","params":{}}\n'
        + b'{"jsonrpc":"2.0","method":"system.shutdown"}\n'
        + request_line(4)
    )
    writer = BytesIO()
    await serve(StreamTransport(reader, writer), handler=handle)
    assert [(r["id"], r["error"]["code"]) for r in map(json.loads, writer.getvalue().splitlines())] == [
        (2, -32600),
        (3, -32602),
    ]
    assert reader.read() == request_line(4)


@pytest.mark.parametrize("fault", ["host", "read", "write"])
async def test_abnormal_stop_joins_handlers_without_extra_output(fault: str) -> None:
    cleaned = asyncio.Event()
    started = asyncio.Event()

    class Broken(Duplex):
        async def read_line(self) -> bytes:
            if fault == "read" and started.is_set():
                raise StdioError(StdioCode.READ_FAILED)
            return await super().read_line()

        async def write_line(self, payload: bytes) -> None:
            raise StdioError(StdioCode.OUTPUT_CLOSED)

    async def handle(request: Request) -> Result:
        if request.method == "fast":
            return {}
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()
        return {}

    transport = Broken()
    await transport.input.put(request_line(1))
    async with asyncio.timeout(3):
        if fault == "host":
            task = asyncio.create_task(serve(transport, handler=handle))
            await transport.waiting.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            if fault == "write":
                await transport.input.put(request_line(2, "fast"))
            with pytest.raises(StdioError) as failed:
                await serve(transport, handler=handle)
            assert failed.value.error is (StdioCode.READ_FAILED if fault == "read" else StdioCode.OUTPUT_CLOSED)
    assert cleaned.is_set() and transport.output.empty()
    assert not any(t.get_name().startswith("stdio.") for t in asyncio.all_tasks())


async def test_duplicate_cancel_does_not_interrupt_timeout_cleanup() -> None:
    transport = Duplex()
    cleaning = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def handle(request: Request) -> Result:
        if request.method == "fast":
            return {}
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            finished.set()
        return {}

    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        group.create_task(serve(transport, handler=handle, limits=Limits(request_timeout=0.05)))
        await transport.input.put(request_line(1))
        await cleaning.wait()
        await transport.input.put(cancel_line(1))
        await transport.input.put(request_line(2, "fast"))
        assert (await transport.receive())["id"] == 2
        release.set()
        assert (await transport.receive())["error"] == {"code": -32003, "message": "Request timed out"}
        assert finished.is_set()
        await transport.input.put(b"")


async def test_eof_drains_instead_of_cancelling_valid_work() -> None:
    transport = Duplex()
    started = asyncio.Event()
    release = asyncio.Event()

    async def handle(request: Request) -> Result:
        started.set()
        await release.wait()
        return {"finished": True}

    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        group.create_task(serve(transport, handler=handle))
        await transport.input.put(request_line(1))
        await started.wait()
        await transport.input.put(b"")
        await asyncio.sleep(0)
        release.set()

    assert await transport.receive() == {"jsonrpc": "2.0", "id": 1, "result": {"finished": True}}
    assert transport.output.empty()


async def test_first_cancel_wins_even_when_cleanup_outlives_deadline() -> None:
    transport = Duplex()
    started = asyncio.Event()
    cleaned = asyncio.Event()

    async def handle(request: Request) -> Result:
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            # 持有资源的 finally 比原请求的剩余时间更长，超时不能再次打断它。
            await asyncio.sleep(0.15)
            cleaned.set()
        return {}

    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        group.create_task(serve(transport, handler=handle, limits=Limits(request_timeout=0.1)))
        await transport.input.put(request_line(1))
        await started.wait()
        await transport.input.put(cancel_line(1))
        assert (await transport.receive())["error"] == {"code": -32002, "message": "Request cancelled"}
        assert cleaned.is_set()
        await transport.input.put(b"")


async def test_host_cancel_during_disconnect_waits_for_handler_cleanup() -> None:
    cleaning = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    failure = StdioError(StdioCode.READ_FAILED)

    class Disconnected(Duplex):
        async def read_line(self) -> bytes:
            if self.input.empty():
                raise failure
            return await super().read_line()

    async def handle(request: Request) -> Result:
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            finished.set()
        return {}

    transport = Disconnected()
    await transport.input.put(request_line(1))
    async with asyncio.timeout(3):
        owner = asyncio.create_task(serve(transport, handler=handle))
        try:
            await cleaning.wait()
            # 断连已触发一次取消。宿主此时停止服务，不能再次打断处理器。
            owner.cancel()
            await asyncio.sleep(0)
        finally:
            release.set()
            [outcome] = await asyncio.gather(owner, return_exceptions=True)

    assert finished.is_set()
    assert outcome is failure
    assert transport.output.empty()


async def test_read_error_stops_output_even_when_a_result_is_ready() -> None:
    ready = asyncio.Event()
    failure = StdioError(StdioCode.READ_FAILED)

    class Disconnected(Duplex):
        async def read_line(self) -> bytes:
            if self.input.empty():
                ready.set()
                raise failure
            return await super().read_line()

    async def handle(request: Request) -> Result:
        await ready.wait()
        return {"done": True}

    transport = Disconnected()
    await transport.input.put(request_line(1))
    async with asyncio.timeout(3):
        with pytest.raises(StdioError) as caught:
            await serve(transport, handler=handle)
    assert caught.value is failure
    assert transport.output.empty()


async def test_handler_that_completed_despite_cancellation_keeps_result() -> None:
    # 处理器可能已经完成提交。调度层不能把明确成功的结果改报为已取消。
    started = asyncio.Event()

    async def handle(request: Request) -> Result:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return {"committed": True}
        pytest.fail("处理器应收到取消通知")

    transport = Duplex()
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        group.create_task(serve(transport, handler=handle))
        await transport.input.put(request_line(1))
        await started.wait()
        await transport.input.put(cancel_line(1))
        assert await transport.receive() == {"jsonrpc": "2.0", "id": 1, "result": {"committed": True}}
        await transport.input.put(b"")

    assert transport.output.empty()
