"""独占连接读写，管理控制消息、流式事件和请求生命周期。"""

import asyncio
import logging
from dataclasses import replace

from app.runtime.resources import wait_for_cleanup
from app.stdio.codes import RpcCode
from app.stdio.methods import ControlMethod
from app.stdio.protocol import (
    Handler,
    Request,
    RequestId,
    Result,
    decode_request,
    encode_response,
    is_request_id,
)
from app.stdio.scheduler import Limits, Scheduler
from app.stdio.transport import Transport

_logger = logging.getLogger(__name__)


class _Connection:
    def __init__(
        self,
        transport: Transport,
        handler: Handler,
        limits: Limits,
    ) -> None:
        self._transport = transport
        self._scheduler = Scheduler(handler, limits)
        self._drain_timeout = limits.drain_timeout

        self._capacity = limits.max_in_flight

        self._frames: dict[asyncio.Future[None], bytes] = {}

        self._ready: asyncio.Future[None] = (
            asyncio.get_running_loop().create_future()
        )

    async def _emit(self, payload: bytes) -> None:
        """提交一个完整事件，等待连接所有者完成写入。"""
        if len(self._frames) >= self._capacity:
            raise RuntimeError("流式帧超过请求上限")

        loop = asyncio.get_running_loop()
        ack: asyncio.Future[None] = loop.create_future()

        self._frames[ack] = payload

        if not self._ready.done():
            self._ready.set_result(None)

        try:
            await ack

        finally:
            # 请求取消时移除尚未开始写入的事件。
            self._frames.pop(ack, None)

    async def _send(
        self,
        request_id: RequestId,
        result: Result,
    ) -> None:
        payload = encode_response(
            request_id,
            result,
        )

        await self._transport.write_line(payload)

    async def _flush_frames(
        self,
        reading: asyncio.Task[Request | RpcCode | None] | None,
    ) -> None:
        """发送当前快照中的流式事件，保证已经开始的帧完整写入。"""
        if self._ready.done():
            self._ready = asyncio.get_running_loop().create_future()

        # 固定本次快照，防止持续产生分片的请求独占连接。
        for ack in tuple(self._frames):
            if ack.done():
                continue

            if reading is not None and reading.done():
                # 输入已经失败时停止继续写入。
                reading.result()

            # 请求取消不能中断已经开始写入的 JSON 帧。
            await self._transport.write_line(
                self._frames[ack],
            )

            if not ack.done():
                ack.set_result(None)

    async def _flush_ready(
        self,
        reading: asyncio.Task[Request | RpcCode | None] | None = None,
    ) -> None:
        """先写入流式事件，再发送已经结束的请求响应。"""
        await self._flush_frames(reading)

        for request_id, result in self._scheduler.take_ready():
            if reading is not None and reading.done():
                reading.result()

            await self._send(
                request_id,
                result,
            )

    async def _read_request(
        self,
    ) -> Request | RpcCode | None:
        """读取普通请求，及时处理无需写入响应的取消通知。"""
        while line := await self._transport.read_line():
            if not line.strip():
                await asyncio.sleep(0)
                continue

            request = decode_request(line)

            if isinstance(request, Request) and request.notification and request.method == ControlMethod.CANCEL:
                # 合法取消通知只操作调度器，不接触 stdout。
                # 即使连接所有者正在等待写入，也可以及时取消请求。
                await self._cancel_request(request)

                # 避免连续控制消息长期占用事件循环。
                await asyncio.sleep(0)
                continue

            return request

        return None

    async def _next_request(
        self,
    ) -> Request | RpcCode | None:
        """等待下一条普通请求，同时发送已经就绪的事件和响应。"""
        reading = asyncio.create_task(
            self._read_request(),
            name="stdio.read",
        )

        try:
            while not reading.done():
                await asyncio.wait(
                    (
                        reading,
                        self._ready,
                        *self._scheduler.tasks,
                    ),
                    return_when=asyncio.FIRST_COMPLETED,
                )

                await self._flush_ready(reading)

            return reading.result()

        except BaseException as exc:
            reading.cancel()

            await wait_for_cleanup(
                asyncio.gather(
                    reading,
                    return_exceptions=True,
                ),
                primary=exc,
            )

            raise

    async def _cancel_request(
        self,
        request: Request,
    ) -> None:
        if not request.notification:
            await self._send(
                request.request_id,
                RpcCode.INVALID_REQUEST,
            )

            return

        params = request.params

        if not isinstance(params, dict):
            return

        if params.keys() != {"id"}:
            return

        if is_request_id(params["id"]):
            self._scheduler.cancel(params["id"])

    async def _accept(
        self,
        request: Request,
    ) -> bool:
        scheduler = self._scheduler

        if (
            not request.notification
            and scheduler.contains(request.request_id)
        ):
            await self._send(
                None,
                RpcCode.INVALID_REQUEST,
            )

            return False

        if request.method == ControlMethod.CANCEL:
            await self._cancel_request(request)

            return False

        if request.method == ControlMethod.SHUTDOWN:
            if request.params == {}:
                return True

            if not request.notification:
                await self._send(
                    request.request_id,
                    RpcCode.INVALID_PARAMS,
                )

            return False

        executable = replace(
            request,
            emit=self._emit,
        )

        if not scheduler.start(executable):
            if request.notification:
                _logger.warning("stdio.notification_busy")

            else:
                await self._send(
                    request.request_id,
                    RpcCode.BUSY,
                )

        return False

    async def _drain(self) -> None:
        """正常 EOF 或关闭请求到达后，继续收取分片和最终响应。"""
        loop = asyncio.get_running_loop()

        timer = loop.call_later(
            self._drain_timeout,
            self._scheduler.cancel_all,
        )

        try:
            while tasks := self._scheduler.tasks:
                await asyncio.wait(
                    (
                        *tasks,
                        self._ready,
                    ),
                    return_when=asyncio.FIRST_COMPLETED,
                )

                await self._flush_ready()

        finally:
            timer.cancel()

    async def run(self) -> None:
        """运行连接，保证响应只由当前服务循环写入。"""
        shutdown: Request | None = None

        try:
            while (request := await self._next_request()) is not None:
                if isinstance(request, RpcCode):
                    await self._send(None, request)

                elif await self._accept(request):
                    shutdown = request
                    break

                # 给刚启动的任务一次执行机会。
                await asyncio.sleep(0)

                # 所有任务都已经完成时，直接交付结果。
                # 仍有运行中的任务时，优先建立下一次读取，
                # 避免首个流式分片阻塞取消通知。
                if all(task.done() for task in self._scheduler.tasks):
                    await self._flush_ready()

            await self._drain()

            if shutdown is not None and not shutdown.notification:
                await self._send(
                    shutdown.request_id,
                    {},
                )

        except BaseException as exc:
            await self._scheduler.close(primary=exc)
            raise


async def serve(
    transport: Transport,
    *,
    handler: Handler,
    limits: Limits | None = None,
) -> None:
    """运行单条连接，正常关闭时等待任务退出，传输错误交给入口。"""
    connection = _Connection(
        transport,
        handler,
        limits or Limits(),
    )

    await connection.run()
