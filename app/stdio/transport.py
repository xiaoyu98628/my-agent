"""独占 POSIX 标准流，限制输入行长度并完整写出响应。"""

import asyncio
import os
import stat
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import BinaryIO, Protocol

from app.runtime.resources import preserve_primary_error, wait_for_cleanup
from app.stdio.codes import StdioCode
from app.stdio.errors import MessageTooLargeError, StdioError

MAX_LINE_BYTES = 1024 * 1024
_CHUNK_BYTES = 64 * 1024
_WRITE_TIMEOUT = 10.0


class Transport(Protocol):
    """单连接的收发接口，空字节串表示 EOF。"""

    async def read_line(self) -> bytes:
        """读取一行或最后一条没有换行符的消息。"""
        ...

    async def write_line(self, payload: bytes) -> None:
        """写完一条已经编码的响应，失败时连接不可复用。"""
        ...


async def _wait_ready(fd: int, *, writing: bool) -> None:
    loop = asyncio.get_running_loop()
    ready = loop.create_future()

    def wake() -> None:
        if not ready.done():
            ready.set_result(None)

    register = loop.add_writer if writing else loop.add_reader
    remove = loop.remove_writer if writing else loop.remove_reader
    register(fd, wake)
    try:
        await ready
    finally:
        remove(fd)


async def _file_call[T](operation: Callable[[], T]) -> T:
    # 普通文件不能依赖就绪通知。取消时等待本次文件操作退出，避免调用方提前关闭文件。
    worker = asyncio.create_task(asyncio.to_thread(operation))
    return await wait_for_cleanup(worker)


class _PipeReader:
    def __init__(self, fd: int) -> None:
        self._fd = fd
        self._buffer = bytearray()

    async def read(self) -> bytes:
        start = 0
        while True:
            end = self._buffer.find(b"\n", start)
            if end >= 0:
                line = bytes(self._buffer[: end + 1])
                del self._buffer[: end + 1]
                return line

            start = len(self._buffer)
            if start > MAX_LINE_BYTES:
                raise MessageTooLargeError

            size = min(_CHUNK_BYTES, MAX_LINE_BYTES + 1 - start)
            try:
                chunk = os.read(self._fd, size)
            except BlockingIOError:
                await _wait_ready(self._fd, writing=False)
                continue

            if not chunk:
                tail = bytes(self._buffer)
                self._buffer.clear()
                return tail

            self._buffer.extend(chunk)


async def _write_pipe(fd: int, payload: bytes) -> None:
    remaining = memoryview(payload)
    while remaining:
        try:
            count = os.write(fd, remaining)
        except BlockingIOError:
            await _wait_ready(fd, writing=True)
            continue

        if not 0 < count <= len(remaining):
            raise StdioError(StdioCode.WRITE_FAILED)

        remaining = remaining[count:]


def _write_file(stream: BinaryIO, payload: bytes) -> None:
    remaining = memoryview(payload)
    while remaining:
        count = stream.write(remaining)
        if count is None or not 0 < count <= len(remaining):
            raise StdioError(StdioCode.WRITE_FAILED)
        remaining = remaining[count:]
    stream.flush()


class StreamTransport:
    """分别选择输入和输出路径。默认的文件路径仅供普通文件或内存流使用。"""

    def __init__(
        self,
        reader: BinaryIO,
        writer: BinaryIO,
        *,
        read_fd: int | None = None,
        write_fd: int | None = None,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._pipe = _PipeReader(read_fd) if read_fd is not None else None
        self._write_fd = write_fd

    async def read_line(self) -> bytes:
        """长度包含换行符。超限后不再尝试恢复当前连接。"""
        try:
            if self._pipe is None:
                line = await _file_call(lambda: self._reader.readline(MAX_LINE_BYTES + 1))
            else:
                line = await self._pipe.read()
        except MessageTooLargeError:
            raise
        except (OSError, ValueError) as exc:
            raise StdioError(StdioCode.READ_FAILED) from exc

        if len(line) > MAX_LINE_BYTES:
            raise MessageTooLargeError

        return line

    async def write_line(self, payload: bytes) -> None:
        """单条响应写超时或断管后立即停止，绝不补写错误帧。"""
        try:
            if self._write_fd is None:
                await _file_call(lambda: _write_file(self._writer, payload))
            else:
                async with asyncio.timeout(_WRITE_TIMEOUT):
                    await _write_pipe(self._write_fd, payload)
        except BrokenPipeError as exc:
            raise StdioError(StdioCode.OUTPUT_CLOSED) from exc
        except (OSError, ValueError) as exc:
            raise StdioError(StdioCode.WRITE_FAILED) from exc


@asynccontextmanager
async def _descriptor(stream: BinaryIO, *, writing: bool) -> AsyncGenerator[int | None]:
    code = StdioCode.WRITE_FAILED if writing else StdioCode.READ_FAILED
    try:
        fd = stream.fileno()
        info = os.fstat(fd)
        is_null = stat.S_ISCHR(info.st_mode) and os.path.samestat(info, os.stat(os.devnull))
        use_file = stat.S_ISREG(info.st_mode) or is_null
        if not use_file:
            blocking = os.get_blocking(fd)
            os.set_blocking(fd, False)
    except (ValueError, OSError) as exc:
        raise StdioError(code) from exc

    if use_file:
        yield None
        return

    try:
        yield fd
    finally:
        try:
            os.set_blocking(fd, blocking)
        except OSError as exc:
            raise StdioError(code) from exc


@asynccontextmanager
async def open_stdio(reader: BinaryIO, writer: BinaryIO) -> AsyncGenerator[StreamTransport]:
    """独占标准流直至退出，恢复原阻塞模式并保留调用方的文件所有权。"""
    if os.name != "posix":
        raise NotImplementedError("当前 stdio 传输仅支持 POSIX")

    async with AsyncExitStack() as stack:
        read_fd = await stack.enter_async_context(
            preserve_primary_error(_descriptor(reader, writing=False), name="标准输入")
        )
        write_fd = await stack.enter_async_context(
            preserve_primary_error(_descriptor(writer, writing=True), name="标准输出")
        )
        yield StreamTransport(reader, writer, read_fd=read_fd, write_fd=write_fd)
