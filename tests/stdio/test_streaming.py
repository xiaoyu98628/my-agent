"""验证真实连接上的分片顺序、背压、取消时序和连接退出时的任务清理。"""

import asyncio
import json

import pytest

from app.stdio.codes import StdioCode
from app.stdio.errors import StdioError
from app.stdio.protocol import Request, Result, encode_notification
from app.stdio.scheduler import Limits
from app.stdio.server import serve
from tests.stdio.duplex import Duplex, cancel_line, request_line

pytestmark = pytest.mark.asyncio


async def _emit(request: Request, seq: int) -> None:
    assert request.emit is not None
    await request.emit(encode_notification("inference.delta", {"request_id": request.request_id, "sequence": seq}))


@pytest.mark.parametrize("stop", [b"", request_line(9, "system.shutdown")], ids=["eof", "shutdown"])
async def test_concurrent_streams_drain_before_shutdown(stop: bytes) -> None:
    transport = Duplex()
    started = asyncio.Barrier(3)
    release = asyncio.Event()
    closed = set()

    async def handle(request: Request) -> Result:
        try:
            await started.wait()
            await release.wait()
            for seq in range(6):
                await _emit(request, seq)
            return {"event_count": 6}
        finally:
            closed.add(request.request_id)

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(serve(transport, handler=handle, limits=Limits(max_in_flight=2)))
        for uid in (1, "1"):
            await transport.input.put(request_line(uid))
        await started.wait()
        await transport.input.put(stop)
        release.set()

    assert closed == {1, "1"}
    frames = [json.loads(transport.output.get_nowait()) for _ in range(transport.output.qsize())]
    if stop:
        assert frames.pop() == {"jsonrpc": "2.0", "id": 9, "result": {}}
    assert len(frames) == 14
    for uid in (1, "1"):
        own = [frame for frame in frames if frame.get("id", frame.get("params", {}).get("request_id")) == uid]
        assert own[-1] == {"jsonrpc": "2.0", "id": uid, "result": {"event_count": 6}}
        assert [item["params"]["sequence"] for item in own[:-1]] == list(range(6))


async def test_backpressure_does_not_advance_stream_or_interrupt_started_frame() -> None:
    writing = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    produced = []

    class SlowOutput(Duplex):
        async def write_line(self, payload: bytes) -> None:
            if b"inference.delta" in payload:
                writing.set()
                await release.wait()
            await super().write_line(payload)

    async def handle(request: Request) -> Result:
        try:
            for seq in range(3):
                produced.append(seq)
                await _emit(request, seq)
            return {}
        finally:
            closed.set()

    transport = SlowOutput()
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(serve(transport, handler=handle, limits=Limits(request_timeout=0.1)))
        await transport.input.put(request_line(1))
        await writing.wait()
        await closed.wait()
        assert produced == [0]
        assert transport.output.empty()
        release.set()
        await transport.input.put(b"")

    assert (await transport.receive())["params"] == {"request_id": 1, "sequence": 0}
    assert (await transport.receive())["error"] == {"code": -32003, "message": "Request timed out"}
    assert transport.output.empty()


async def test_timeout_discards_only_frames_that_have_not_started_writing() -> None:
    writing = asyncio.Event()
    queued = asyncio.Event()
    release = asyncio.Event()
    closed = {uid: asyncio.Event() for uid in ("first", "second")}

    class SlowOutput(Duplex):
        async def write_line(self, payload: bytes) -> None:
            if b"inference.delta" in payload:
                writing.set()
                await release.wait()
            await super().write_line(payload)

    transport = SlowOutput()

    async def handle(request: Request) -> Result:
        uid = request.request_id
        assert isinstance(uid, str)
        try:
            if uid == "first":
                # 两个请求均已启动，连接正在等待下一行。
                await transport.waiting.wait()
            else:
                await writing.wait()
                queued.set()
            await _emit(request, 0)
            return {}
        finally:
            closed[uid].set()

    for uid in closed:
        await transport.input.put(request_line(uid))
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(serve(transport, handler=handle, limits=Limits(request_timeout=0.25)))
        await queued.wait()
        for event in closed.values():
            await event.wait()
        release.set()
        await transport.input.put(b"")

    assert transport.output.qsize() == 3
    assert (await transport.receive())["params"] == {"request_id": "first", "sequence": 0}
    replies = [await transport.receive() for _ in range(2)]
    assert {reply["id"] for reply in replies} == set(closed)
    assert all(reply["error"] == {"code": -32003, "message": "Request timed out"} for reply in replies)


async def test_cancel_read_during_another_stream_write_wins_before_timeout() -> None:
    # A 正在等模型，B 的一帧卡在 stdout。已由 read_line 读到的取消不能等 B 写完才处理。
    reading = asyncio.Event()
    writing = asyncio.Event()
    cancel_read = asyncio.Event()
    stopped = asyncio.Event()

    class SlowOutput(Duplex):
        async def read_line(self) -> bytes:
            if self.input.empty():
                reading.set()
            line = await super().read_line()
            if line == cancel_line("a"):
                assert not stopped.is_set()
                cancel_read.set()
            return line

        async def write_line(self, payload: bytes) -> None:
            if b"inference.delta" in payload:
                writing.set()
                await stopped.wait()
            await super().write_line(payload)

    async def handle(request: Request) -> Result:
        if request.request_id == "a":
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        await reading.wait()
        await _emit(request, 0)
        return {}

    transport = SlowOutput()
    await transport.input.put(request_line("a"))
    await transport.input.put(request_line("b"))
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(serve(transport, handler=handle, limits=Limits(request_timeout=0.5)))
        await writing.wait()
        await transport.input.put(cancel_line("a"))
        await cancel_read.wait()
        await stopped.wait()
        await transport.input.put(b"")

    frames = [json.loads(transport.output.get_nowait()) for _ in range(transport.output.qsize())]
    replies = {frame["id"]: frame for frame in frames if "id" in frame}
    assert replies["a"]["error"] == {"code": -32002, "message": "Request cancelled"}
    assert replies["b"]["result"] == {}
    assert len(frames) == 3


@pytest.mark.parametrize("fault", ["read", "write", "host"])
async def test_broken_connection_joins_all_streams(fault: str) -> None:
    started = asyncio.Barrier(2)
    writing = asyncio.Event()
    closed = set()
    failure = StdioError(StdioCode.READ_FAILED if fault == "read" else StdioCode.OUTPUT_CLOSED)

    class Interrupted(Duplex):
        async def read_line(self) -> bytes:
            if fault == "read" and self.input.empty():
                await writing.wait()
                raise failure
            return await super().read_line()

        async def write_line(self, payload: bytes) -> None:
            writing.set()
            if fault == "write":
                raise failure
            if fault == "host":
                await asyncio.Event().wait()
            await super().write_line(payload)

    async def handle(request: Request) -> Result:
        try:
            await started.wait()
            await _emit(request, 0)
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            closed.add(request.request_id)
        return {}

    transport = Interrupted()
    for uid in (1, 2):
        await transport.input.put(request_line(uid))

    async with asyncio.timeout(5):
        if fault == "host":
            task = asyncio.create_task(serve(transport, handler=handle))
            try:
                await writing.wait()
            finally:
                task.cancel()
                (outcome,) = await asyncio.gather(task, return_exceptions=True)
            assert isinstance(outcome, asyncio.CancelledError)
        else:
            with pytest.raises(StdioError) as caught:
                await serve(transport, handler=handle)
            assert caught.value is failure

    assert closed == {1, 2}
    assert transport.output.qsize() <= (1 if fault == "read" else 0)
    assert not any(t.get_name().startswith("stdio.") for t in asyncio.all_tasks())
