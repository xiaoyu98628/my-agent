"""通过受控异步处理器验证并发、取消、背压、异常传播和关闭顺序。"""

import asyncio
import json
from io import BytesIO

import pytest

from app.stdio.codes import RpcCode, StdioCode
from app.stdio.errors import StdioError
from app.stdio.protocol import Request, RequestId, Result
from app.stdio.scheduler import Limits, Scheduler
from app.stdio.server import serve
from app.stdio.transport import StreamTransport

pytestmark = pytest.mark.asyncio


def _request(uid: RequestId, method: str = "wait", **params: object) -> bytes:
    return (json.dumps({"jsonrpc": "2.0", "id": uid, "method": method, "params": params}) + "\n").encode()


def _cancel(uid: object) -> bytes:
    return (json.dumps({"jsonrpc": "2.0", "method": "request.cancel", "params": {"id": uid}}) + "\n").encode()


class _Duplex:
    def __init__(self) -> None:
        self.input = asyncio.Queue[bytes](maxsize=32)
        self.output = asyncio.Queue[bytes](maxsize=32)
        self.writing = False
        self.waiting = asyncio.Event()

    async def read_line(self) -> bytes:
        if self.input.empty():
            self.waiting.set()
        return await self.input.get()

    async def write_line(self, payload: bytes) -> None:
        assert not self.writing
        self.writing = True
        await asyncio.sleep(0)
        await self.output.put(payload)
        self.writing = False

    async def receive(self) -> dict[str, object]:
        return json.loads(await self.output.get())


@pytest.mark.parametrize("uid", [0, None, "", "a"])
async def test_full_connection_still_accepts_cancellation(uid: RequestId) -> None:
    transport = _Duplex()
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
        await transport.input.put(_request(uid))
        await transport.input.put(_cancel(False))
        await transport.input.put(_cancel("unknown"))
        await transport.input.put(_request(23))
        assert await transport.receive() == {
            "jsonrpc": "2.0",
            "id": 23,
            "error": {"code": -32001, "message": "Server busy"},
        }
        assert not cleaned.is_set()
        await transport.input.put(_cancel(uid))
        await transport.input.put(_cancel(uid))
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
    transport = _Duplex()
    release = asyncio.Event()
    calls = []

    async def handle(request: Request) -> Result:
        calls.append(request.request_id)
        if request.method == "wait":
            await release.wait()
        return {"done": True}

    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        group.create_task(serve(transport, handler=handle))
        await transport.input.put(_request(1))
        await transport.input.put(_request(1, "duplicate"))
        await transport.input.put(_request("1", "fast"))
        duplicate = await transport.receive()
        assert duplicate["id"] is None and duplicate["error"] == {"code": -32600, "message": "Invalid Request"}
        assert (await transport.receive())["id"] == "1"
        release.set()
        assert (await transport.receive())["id"] == 1

        await transport.input.put(_request(1, "reuse"))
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

    reader = BytesIO(_request(1) + _request(2, "backend"))
    writer = BytesIO()
    async with asyncio.timeout(3):
        await serve(StreamTransport(reader, writer), handler=handle, limits=Limits(request_timeout=0.03))

    results = [json.loads(line) for line in writer.getvalue().splitlines()]
    assert {r["id"]: r["error"]["code"] for r in results} == {1: -32003, 2: -32603}
    assert "private-detail" not in caplog.text


@pytest.mark.parametrize("stop", [b"", _request(9, "system.shutdown")])
async def test_stop_grace_expires_and_cleanup_precedes_ack(stop: bytes) -> None:
    transport = _Duplex()
    cleaned = asyncio.Event()

    async def handle(request: Request) -> Result:
        assert request.request_id == 1
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()
        return {}

    await transport.input.put(_request(1))
    await transport.input.put(stop)
    await transport.input.put(_request(2))
    async with asyncio.timeout(3):
        await serve(transport, handler=handle, limits=Limits(max_in_flight=1, drain_timeout=0.03))
    assert cleaned.is_set()
    assert (await transport.receive())["error"] == {"code": -32002, "message": "Request cancelled"}
    if stop:
        assert await transport.receive() == {"jsonrpc": "2.0", "id": 9, "result": {}}
    assert transport.output.empty()
    assert transport.input.qsize() == 1


async def test_control_messages_never_reach_dispatch() -> None:
    async def handle(request: Request) -> Result:
        pytest.fail("控制消息不能进入业务路由")

    reader = BytesIO(
        _request(2, "request.cancel", id=12)
        + _request(3, "system.shutdown", invalid=True)
        + b'{"jsonrpc":"2.0","method":"request.cancel","params":{}}\n'
        + b'{"jsonrpc":"2.0","method":"system.shutdown"}\n'
        + _request(4)
    )
    writer = BytesIO()
    await serve(StreamTransport(reader, writer), handler=handle)
    assert [(r["id"], r["error"]["code"]) for r in map(json.loads, writer.getvalue().splitlines())] == [
        (2, -32600),
        (3, -32602),
    ]
    assert reader.read() == _request(4)


@pytest.mark.parametrize("fault", ["host", "read", "write"])
async def test_abnormal_stop_joins_handlers_without_extra_output(fault: str) -> None:
    cleaned = asyncio.Event()
    started = asyncio.Event()

    class Broken(_Duplex):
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
    await transport.input.put(_request(1))
    async with asyncio.timeout(3):
        if fault == "host":
            task = asyncio.create_task(serve(transport, handler=handle))
            await transport.waiting.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            if fault == "write":
                await transport.input.put(_request(2, "fast"))
            with pytest.raises(StdioError) as failed:
                await serve(transport, handler=handle)
            assert failed.value.error is (StdioCode.READ_FAILED if fault == "read" else StdioCode.OUTPUT_CLOSED)
    assert cleaned.is_set() and transport.output.empty()
    assert not any(t.get_name().startswith("stdio.") for t in asyncio.all_tasks())


async def test_duplicate_cancel_does_not_interrupt_timeout_cleanup() -> None:
    transport = _Duplex()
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
        await transport.input.put(_request(1))
        await cleaning.wait()
        await transport.input.put(_cancel(1))
        await transport.input.put(_request(2, "fast"))
        assert (await transport.receive())["id"] == 2
        release.set()
        assert (await transport.receive())["error"] == {"code": -32003, "message": "Request timed out"}
        assert finished.is_set()
        await transport.input.put(b"")


async def test_eof_drains_instead_of_cancelling_valid_work() -> None:
    transport = _Duplex()
    started = asyncio.Event()
    release = asyncio.Event()

    async def handle(request: Request) -> Result:
        started.set()
        await release.wait()
        return {"finished": True}

    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        group.create_task(serve(transport, handler=handle))
        await transport.input.put(_request(1))
        await started.wait()
        await transport.input.put(b"")
        await asyncio.sleep(0)
        release.set()

    assert await transport.receive() == {"jsonrpc": "2.0", "id": 1, "result": {"finished": True}}
    assert transport.output.empty()


async def test_first_cancel_wins_even_when_cleanup_outlives_deadline() -> None:
    transport = _Duplex()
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
        await transport.input.put(_request(1))
        await started.wait()
        await transport.input.put(_cancel(1))
        assert (await transport.receive())["error"] == {"code": -32002, "message": "Request cancelled"}
        assert cleaned.is_set()
        await transport.input.put(b"")


async def test_host_cancel_during_disconnect_waits_for_handler_cleanup() -> None:
    cleaning = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    failure = StdioError(StdioCode.READ_FAILED)

    class Disconnected(_Duplex):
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
    await transport.input.put(_request(1))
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

    class Disconnected(_Duplex):
        async def read_line(self) -> bytes:
            if self.input.empty():
                ready.set()
                raise failure
            return await super().read_line()

    async def handle(request: Request) -> Result:
        await ready.wait()
        return {"done": True}

    transport = Disconnected()
    await transport.input.put(_request(1))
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

    transport = _Duplex()
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        group.create_task(serve(transport, handler=handle))
        await transport.input.put(_request(1))
        await started.wait()
        await transport.input.put(_cancel(1))
        assert await transport.receive() == {"jsonrpc": "2.0", "id": 1, "result": {"committed": True}}
        await transport.input.put(b"")

    assert transport.output.empty()
