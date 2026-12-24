"""独占连接的读写顺序，处理控制消息并监督有限的请求任务。"""

import asyncio
import logging

from app.runtime.resources import wait_for_cleanup
from app.stdio.codes import RpcCode
from app.stdio.protocol import Request, RequestId, Result, decode_request, encode_response, is_request_id
from app.stdio.router import Handler
from app.stdio.scheduler import Limits, Scheduler
from app.stdio.transport import Transport

_logger = logging.getLogger(__name__)


class _Connection:
    def __init__(self, transport: Transport, handler: Handler, limits: Limits) -> None:
        self._transport = transport
        self._scheduler = Scheduler(handler, limits)
        self._drain_timeout = limits.drain_timeout

    async def _send(self, request_id: RequestId, result: Result) -> None:
        await self._transport.write_line(encode_response(request_id, result))

    async def _flush_ready(self, reading: asyncio.Task[bytes] | None = None) -> None:
        for request_id, result in self._scheduler.take_ready():
            # 等待上一次写入时也可能断连。读取失败后不再开始新的写入，正常 EOF 仍可发送。
            if reading is not None and reading.done():
                reading.result()

            await self._send(request_id, result)

    async def _next_line(self) -> bytes:
        # 输入可能长时间保持打开，已完成的任务必须能唤醒服务循环。
        reading = asyncio.create_task(self._transport.read_line(), name="stdio.read")

        try:
            while not reading.done():
                await asyncio.wait(
                    (reading, *self._scheduler.tasks),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                await self._flush_ready(reading)

            return reading.result()

        except BaseException as exc:
            reading.cancel()
            await wait_for_cleanup(asyncio.gather(reading, return_exceptions=True), primary=exc)
            raise

    async def _accept(self, request: Request) -> bool:
        scheduler = self._scheduler

        if not request.notification and scheduler.contains(request.request_id):
            # 不把重复请求的错误归给仍在执行的原调用。
            await self._send(None, RpcCode.INVALID_REQUEST)
            return False

        if request.method == "request.cancel":
            params = request.params

            if not request.notification:
                await self._send(request.request_id, RpcCode.INVALID_REQUEST)
            elif isinstance(params, dict) and params.keys() == {"id"} and is_request_id(params["id"]):
                scheduler.cancel(params["id"])

            return False

        if request.method == "system.shutdown":
            if request.params == {}:
                return True

            if not request.notification:
                await self._send(request.request_id, RpcCode.INVALID_PARAMS)

            return False

        if not scheduler.start(request):
            if request.notification:
                _logger.warning("stdio.notification_busy")
            else:
                await self._send(request.request_id, RpcCode.BUSY)

        return False

    async def _drain(self) -> None:
        # 正常 EOF 可能来自客户端关闭写端后等待结果，先给既有调用完成的机会。
        loop = asyncio.get_running_loop()
        timer = loop.call_later(self._drain_timeout, self._scheduler.cancel_all)

        try:
            while tasks := self._scheduler.tasks:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                await self._flush_ready()
        finally:
            timer.cancel()

    async def run(self) -> None:
        shutdown: Request | None = None

        try:
            while line := await self._next_line():
                if not line.strip():
                    continue

                request = decode_request(line)

                if isinstance(request, RpcCode):
                    await self._send(None, request)
                elif await self._accept(request):
                    shutdown = request
                    break

                # 给立即完成的处理器一个运行机会，避免同一批短请求被误判为重复。
                await asyncio.sleep(0)
                await self._flush_ready()

            await self._drain()

            if shutdown is not None and not shutdown.notification:
                await self._send(shutdown.request_id, {})

        except BaseException as exc:
            # 正常退出已由 _drain 收完全部任务，异常退出才需要主动取消。
            await self._scheduler.close(primary=exc)
            raise


async def serve(transport: Transport, *, handler: Handler, limits: Limits | None = None) -> None:
    """运行一条连接，EOF 或合法关闭消息正常返回，传输错误交给进程入口。"""
    await _Connection(transport, handler, limits or Limits()).run()
