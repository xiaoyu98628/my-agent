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


class _BlockedOutput(Duplex):
    """用事件控制第一次写入何时完成，同时检测绕过该写入的并发输出。"""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def write_line(self, payload: bytes) -> None:
        assert not self.started.is_set() or self.release.is_set()
        self.started.set()
        await self.release.wait()
        await super().write_line(payload)


async def test_busy_reply_holds_id_until_delivery_then_allows_reuse() -> None:
    """阻塞中的拒绝响应占用 ID，重复请求不能覆盖它，写完后 ID 可以复用。"""
    transport = _BlockedOutput()
    cancelled = asyncio.Event()
    calls = []

    async def handle(request: Request) -> Result:
        calls.append(request.request_id)
        if request.request_id == 1:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return {}

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(serve(transport, handler=handle, limits=Limits(max_in_flight=1)))
        await transport.input.put(request_line(1))
        await transport.input.put(request_line(2))
        await transport.started.wait()
        await transport.input.put(request_line(2))
        await transport.input.put(cancel_line(1))
        await cancelled.wait()
        transport.release.set()
        frames = [await transport.receive() for _ in range(3)]
        assert [frame["id"] for frame in frames] == [2, None, 1]
        for frame, code in zip(frames, (-32001, -32600, -32002), strict=True):
            error = frame["error"]
            assert isinstance(error, dict) and error["code"] == code
        await transport.input.put(request_line(2))
        await transport.input.put(b"")

    assert calls == [1, 2]
    assert await transport.receive() == {"jsonrpc": "2.0", "id": 2, "result": {}}
    assert transport.output.empty()


@pytest.mark.parametrize("mode", ["delta", "result"])
async def test_cancel_behind_ordinary_requests_during_blocked_output(mode: str) -> None:
    transport = _BlockedOutput()
    stopped = asyncio.Event()
    calls = []

    async def handle(request: Request) -> Result:
        calls.append(request.request_id)
        if request.request_id == "a":
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        if request.request_id == "b" and mode == "delta":
            await _emit(request, 0)
        return {"done": True}

    limits = Limits(max_in_flight=2, request_timeout=30)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(serve(transport, handler=handle, limits=limits))
        await transport.input.put(request_line("a"))
        await transport.input.put(request_line("b"))
        await transport.started.wait()

        # 即使 B 的业务任务已结束，终态未交付时仍须保留 ID 和容量。
        for uid in ("b", "c", "d"):
            await transport.input.put(request_line(uid))
        await transport.input.put(cancel_line("a"))
        await stopped.wait()
        assert calls == ["a", "b"]
        assert transport.output.empty()
        transport.release.set()

        count = 6 if mode == "delta" else 5
        frames = [await transport.receive() for _ in range(count)]
        if mode == "delta":
            assert frames.pop(0)["params"] == {"request_id": "b", "sequence": 0}
        assert {frame["id"] for frame in frames} == {"a", "b", "c", "d", None}
        assert [f for f in frames if "result" in f] == [{"jsonrpc": "2.0", "id": "b", "result": {"done": True}}]
        assert {f["id"]: f.get("error") for f in frames if "error" in f} == {
            "a": {"code": -32002, "message": "Request cancelled"},
            None: {"code": -32600, "message": "Invalid Request"},
            "c": {"code": -32001, "message": "Server busy"},
            "d": {"code": -32001, "message": "Server busy"},
        }

        await transport.input.put(request_line("b"))
        await transport.input.put(request_line("end", "system.shutdown"))

    assert calls == ["a", "b", "b"]
    assert transport.output.qsize() == (3 if mode == "delta" else 2)
    if mode == "delta":
        assert (await transport.receive())["params"] == {"request_id": "b", "sequence": 0}
    assert await transport.receive() == {"jsonrpc": "2.0", "id": "b", "result": {"done": True}}
    assert await transport.receive() == {"jsonrpc": "2.0", "id": "end", "result": {}}


@pytest.mark.parametrize("stop", [b"", request_line("end", "system.shutdown")], ids=["eof", "shutdown"])
async def test_grace_period_starts_while_stdout_is_blocked(stop: bytes) -> None:
    transport = _BlockedOutput()
    cleaned = asyncio.Event()

    async def handle(request: Request) -> Result:
        try:
            await _emit(request, 0)
            return {"event_count": 1}
        finally:
            cleaned.set()

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        owner = group.create_task(serve(transport, handler=handle, limits=Limits(drain_timeout=0.05)))
        await transport.input.put(request_line(1))
        await transport.started.wait()
        await transport.input.put(stop)
        await transport.input.put(request_line("after-stop"))
        # 关闭计时器必须能打断等待写入确认的请求，同时保留已经开始的协议帧。
        await cleaned.wait()
        assert not owner.done() and transport.output.empty()
        transport.release.set()

    assert transport.input.get_nowait() == request_line("after-stop")
    assert transport.output.qsize() == (3 if stop else 2)
    assert (await transport.receive())["params"] == {"request_id": 1, "sequence": 0}
    assert (await transport.receive())["error"] == {"code": -32002, "message": "Request cancelled"}
    if stop:
        assert await transport.receive() == {"jsonrpc": "2.0", "id": "end", "result": {}}


@pytest.mark.parametrize("target", ["writing", "queued"])
async def test_cancel_preserves_started_frame_and_withdraws_queued_frame(target: str) -> None:
    transport = _BlockedOutput()
    queued = asyncio.Event()
    cleaned = {uid: asyncio.Event() for uid in ("writing", "queued")}

    async def handle(request: Request) -> Result:
        uid = request.request_id
        assert isinstance(uid, str)
        try:
            if uid == "queued":
                await transport.started.wait()
                queued.set()
            await _emit(request, 0)
            return {"event_count": 1}
        finally:
            cleaned[uid].set()

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(serve(transport, handler=handle))
        for uid in cleaned:
            await transport.input.put(request_line(uid))
        await queued.wait()
        await transport.input.put(cancel_line(target))
        await cleaned[target].wait()
        assert transport.output.empty()
        transport.release.set()
        await transport.input.put(b"")

    frames = [json.loads(transport.output.get_nowait()) for _ in range(transport.output.qsize())]
    expected = ["writing", "queued"] if target == "writing" else ["writing"]
    assert [frame["params"]["request_id"] for frame in frames if "method" in frame] == expected
    assert len(frames) == len(expected) + 2
    assert all(event.is_set() for event in cleaned.values())
    other = "queued" if target == "writing" else "writing"
    assert frames[0]["method"] == "inference.delta"
    assert {"jsonrpc": "2.0", "id": target, "error": {"code": -32002, "message": "Request cancelled"}} in frames
    assert {"jsonrpc": "2.0", "id": other, "result": {"event_count": 1}} in frames


async def test_rejection_backlog_is_bounded_and_disconnect_joins_tasks() -> None:
    transport = _BlockedOutput()
    cleaned = asyncio.Event()
    started = []

    async def handle(request: Request) -> Result:
        started.append(request.request_id)
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()
        return {}

    # 第一条业务请求占满容量。含正在写入的 BUSY 响应在内，共允许积压 32 条。
    for uid in range(32):
        await transport.input.put(request_line(uid))
    async with asyncio.timeout(5):
        owner = asyncio.create_task(serve(transport, handler=handle, limits=Limits(max_in_flight=1)))
        try:
            await transport.started.wait()
            await transport.waiting.wait()
            transport.waiting.clear()
            await transport.input.put(request_line(32))
            await transport.waiting.wait()
            assert not owner.done()
            await transport.input.put(request_line(33))
            with pytest.raises(StdioError) as caught:
                await owner
            assert caught.value.error is StdioCode.OUTPUT_BACKLOG
        finally:
            if not owner.done():
                owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)

    assert started == [0]
    assert cleaned.is_set() and transport.output.empty()
    assert not any(t.get_name().startswith("stdio.") for t in asyncio.all_tasks())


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
