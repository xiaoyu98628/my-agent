"""通过真实 POSIX 管道、伪终端、普通文件验证标准流边界与取消清理。"""

import asyncio
import json
import os
import threading
from collections.abc import Generator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import BinaryIO

import pytest

from app.stdio import transport
from app.stdio.codes import StdioCode
from app.stdio.errors import MessageTooLargeError, StdioError
from app.stdio.protocol import Request, Result, encode_notification
from app.stdio.server import serve
from app.stdio.transport import MAX_LINE_BYTES, StreamTransport, open_stdio
from tests.stdio.duplex import cancel_line, request_line

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name != "posix", reason="POSIX 描述符")]


@contextmanager
def _pipe() -> Generator[tuple[BinaryIO, BinaryIO]]:
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb") as writer:
        yield reader, writer


async def test_read_some_bytes_then_cancel_then_resume() -> None:
    with _pipe() as (reader, writer):
        async with asyncio.timeout(3), open_stdio(reader, writer) as connection:
            assert not os.get_blocking(reader.fileno()) and not os.get_blocking(writer.fileno())
            os.write(writer.fileno(), b"abc")
            task = asyncio.create_task(connection.read_line())
            await asyncio.sleep(0)
            assert not task.done()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            os.write(writer.fileno(), b"def\nsecond\ntail")
            assert await connection.read_line() == b"abcdef\n"
            assert await connection.read_line() == b"second\n"
        assert os.get_blocking(reader.fileno()) and os.get_blocking(writer.fileno())


async def test_final_unterminated_line() -> None:
    sink = await asyncio.to_thread(lambda: open(os.devnull, "wb"))
    with sink, _pipe() as (reader, writer):
        writer.write(b"first\nlast")
        writer.close()
        async with asyncio.timeout(3), open_stdio(reader, sink) as connection:
            assert await connection.read_line() == b"first\n"
            assert await connection.read_line() == b"last"
            assert await connection.read_line() == b""


@pytest.mark.parametrize("extra", [0, 1])
async def test_large_frame_across_many_short_writes(extra: int) -> None:
    with _pipe() as (reader, writer):
        async with asyncio.timeout(5), open_stdio(reader, writer) as connection, asyncio.TaskGroup() as group:
            payload = b"a" * (MAX_LINE_BYTES - 1 + extra) + b"\n"
            group.create_task(connection.write_line(payload))
            if extra:
                with pytest.raises(MessageTooLargeError):
                    await connection.read_line()
            else:
                assert await connection.read_line() == payload


async def test_backpressure_timeout_and_descriptor_restoration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transport, "_WRITE_TIMEOUT", 0.03)
    with _pipe() as (reader, writer):
        async with asyncio.timeout(3):
            with pytest.raises(StdioError) as failed:
                async with open_stdio(reader, writer) as connection:
                    await connection.write_line(b"x" * (4 * MAX_LINE_BYTES))
            assert failed.value.error is StdioCode.WRITE_FAILED
            assert isinstance(failed.value.__cause__, TimeoutError)
            assert os.get_blocking(reader.fileno()) and os.get_blocking(writer.fileno())


async def test_cancel_after_partial_pipe_write_finishes_frame_then_releases_request() -> None:
    """从真实管道取走首字节后暂停消费，取消请求不能截断在途的 JSON。"""
    payload = encode_notification("inference.delta", {"request_id": 1, "sequence": 0, "text": "x" * 900_000})
    cleaned = asyncio.Event()

    async def handle(request: Request) -> Result:
        assert request.emit is not None
        try:
            await request.emit(payload)
            pytest.fail("宿主恢复读取前，取消应已到达处理器")
        finally:
            cleaned.set()

    with _pipe() as (source, stdin), _pipe() as (stdout, sink):
        async with (
            asyncio.timeout(5),
            open_stdio(source, sink) as server,
            open_stdio(stdout, stdin) as host,
            asyncio.TaskGroup() as group,
        ):
            group.create_task(serve(server, handler=handle))
            await host.write_line(request_line(1))
            loop = asyncio.get_running_loop()
            readable = asyncio.Event()
            loop.add_reader(stdout.fileno(), readable.set)
            try:
                await readable.wait()
                first = os.read(stdout.fileno(), 1)
            finally:
                loop.remove_reader(stdout.fileno())
            await host.write_line(cancel_line(1))
            await cleaned.wait()
            await host.write_line(request_line(2, "system.shutdown"))
            assert first + await host.read_line() == payload
            assert json.loads(await host.read_line()) == {
                "jsonrpc": "2.0",
                "id": 1,
                "error": {"code": -32002, "message": "Request cancelled"},
            }
            assert json.loads(await host.read_line()) == {"jsonrpc": "2.0", "id": 2, "result": {}}
        assert all(os.get_blocking(file.fileno()) for file in (source, stdin, stdout, sink))


async def test_regular_file_redirection(tmp_path: Path) -> None:
    source = tmp_path / "in.jsonl"
    output = tmp_path / "out.jsonl"
    source.write_bytes(b"first\nlast")
    with source.open("rb") as reader, output.open("wb") as writer:
        async with open_stdio(reader, writer) as connection:
            assert await connection.read_line() == b"first\n"
            assert await connection.read_line() == b"last"
            assert await connection.read_line() == b""
            await connection.write_line(b"done\n")
            assert await asyncio.to_thread(output.read_bytes) == b"done\n"
        assert not reader.closed and not writer.closed


async def test_terminal_input_and_output() -> None:
    import tty

    master, slave = os.openpty()
    with os.fdopen(master, "rb") as reader, os.fdopen(slave, "wb") as writer:
        tty.setraw(slave)
        async with asyncio.timeout(3), open_stdio(reader, writer) as connection:
            await connection.write_line("你好\n".encode())
            assert await connection.read_line() == "你好\n".encode()
        assert os.get_blocking(master) and os.get_blocking(slave)


async def test_partial_setup_restores_input() -> None:
    with _pipe() as (reader, writer):
        writer.close()
        with pytest.raises(StdioError) as failed:
            async with open_stdio(reader, writer):
                pytest.fail("无效的输出不能启动服务")
        assert failed.value.error is StdioCode.WRITE_FAILED
        assert os.get_blocking(reader.fileno())


async def test_repeated_cancel_does_not_abandon_file_operation() -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()

    class SlowInput(BytesIO):
        def readline(self, size: int | None = -1, /) -> bytes:
            loop.call_soon_threadsafe(started.set)
            if not release.wait(3):
                raise TimeoutError
            data = super().readline(size)
            finished.set()
            return data

    with SlowInput(b"line\n") as reader, BytesIO() as writer:
        async with asyncio.timeout(5):
            task = asyncio.create_task(StreamTransport(reader, writer).read_line())
            try:
                await started.wait()
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                # 即使再次取消，调用方也不能在工作线程仍使用文件时提前收到退出通知。
                done, _ = await asyncio.wait([task], timeout=0.05)
            finally:
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
                closed_safely = finished.is_set()
                assert await asyncio.to_thread(finished.wait, 1)

        assert not done
        assert closed_safely
