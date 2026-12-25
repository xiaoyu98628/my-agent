"""在单连接上独立推进读取、写入和请求生命周期。"""

import asyncio
import logging
from collections import deque
from dataclasses import dataclass, replace

from app.runtime.resources import wait_for_cleanup
from app.stdio.codes import RpcCode, StdioCode
from app.stdio.errors import StdioError
from app.stdio.methods import ControlMethod
from app.stdio.protocol import (
    MAX_OUTPUT_BYTES,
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

_MAX_REJECTIONS = 32

type _Input = Request | RpcCode | None


@dataclass(slots=True, repr=False)
class _Frame:
    """一条尚未完成交付的协议消息。

    ack 存在时表示流式事件。
    holds_id 表示写入完成前必须保留请求 ID。
    rejected 表示连接直接生成的拒绝响应。
    """

    payload: bytes
    ack: asyncio.Future[None] | None = None
    request_id: RequestId = None
    holds_id: bool = False
    rejected: bool = False


class _Connection:
    """拥有单条连接的全部读写任务和请求调度状态。"""

    def __init__(
        self,
        transport: Transport,
        handler: Handler,
        limits: Limits,
    ) -> None:
        self._io = transport
        self._limits = limits
        self._scheduler = Scheduler(handler, limits)

        self._out: deque[_Frame] = deque()

        self._wake: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        self._reading: asyncio.Task[_Input] | None = None
        self._writing: asyncio.Task[None] | None = None

        self._timer: asyncio.TimerHandle | None = None
        self._shutdown: Request | None = None

        self._failed = False

    async def _emit(
        self,
        payload: bytes,
    ) -> None:
        """提交一个流式事件，等待连接完成写入。"""
        task = asyncio.current_task()

        if task is None or task not in self._scheduler.tasks:
            raise RuntimeError("只能在当前请求任务中发送事件")

        if self._failed or task.cancelling():
            raise asyncio.CancelledError

        if len(payload) > MAX_OUTPUT_BYTES:
            raise ValueError("事件超过协议上限")

        pending = sum(frame.ack is not None for frame in self._out)

        if pending >= self._limits.max_in_flight:
            raise RuntimeError("流式事件超过并发上限")

        ack: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        self._out.append(
            _Frame(
                payload=payload,
                ack=ack,
            )
        )

        if not self._wake.done():
            self._wake.set_result(None)

        # 请求被取消时，等待中的 ack 会随之取消。
        # 写入任务通过 ack 判断该帧是否尚需交付。
        await ack

    def _reply(
        self,
        uid: RequestId,
        result: Result,
        *,
        rejected: bool = False,
        holds: bool = True,
    ) -> None:
        """加入最终响应或协议拒绝响应。"""
        if rejected:
            count = sum(frame.rejected for frame in self._out)

            if count >= _MAX_REJECTIONS:
                raise StdioError(
                    StdioCode.OUTPUT_BACKLOG,
                )

        self._out.append(
            _Frame(
                payload=encode_response(uid, result),
                request_id=uid,
                holds_id=holds,
                rejected=rejected,
            )
        )

    def _stop(
        self,
        request: Request | None = None,
    ) -> None:
        """停止继续读取输入，并启动正常关闭宽限期。"""
        self._shutdown = request

        self._timer = asyncio.get_running_loop().call_later(
            self._limits.drain_timeout,
            self._scheduler.cancel_all,
        )

    def _accept(
        self,
        request: Request,
    ) -> None:
        """检查控制方法、请求 ID 和剩余容量。"""
        uid = request.request_id

        if not request.notification and (
            self._scheduler.contains(uid) or any(frame.holds_id and frame.request_id == uid for frame in self._out)
        ):
            self._reply(
                None,
                RpcCode.INVALID_REQUEST,
                rejected=True,
                holds=False,
            )
            return

        # 合法取消通知已经由读取任务处理。
        # 到达这里的取消方法携带了请求 ID。
        if request.method == ControlMethod.CANCEL:
            self._reply(
                uid,
                RpcCode.INVALID_REQUEST,
                rejected=True,
            )
            return

        if request.method == ControlMethod.SHUTDOWN:
            if request.params == {}:
                self._stop(request)

            elif not request.notification:
                self._reply(
                    uid,
                    RpcCode.INVALID_PARAMS,
                    rejected=True,
                )

            return

        # 已结束但尚未写出最终响应的请求继续占用容量。
        # 慢速宿主不能导致已经完成的业务结果无限积压。
        ready = sum(frame.holds_id and not frame.rejected for frame in self._out)

        used = len(self._scheduler.tasks) + ready

        if used < self._limits.max_in_flight and self._scheduler.start(replace(request, emit=self._emit)):
            return

        if request.notification:
            _logger.warning("stdio.notification_busy")

        else:
            self._reply(
                uid,
                RpcCode.BUSY,
                rejected=True,
            )

    async def _read(self) -> _Input:
        """读取普通请求，合法取消通知在读取后立即生效。"""
        while line := await self._io.read_line():
            if line.strip():
                request = decode_request(line)

                if isinstance(request, RpcCode) or not request.notification or request.method != ControlMethod.CANCEL:
                    return request

                params = request.params

                if isinstance(params, dict) and params.keys() == {"id"} and is_request_id(params["id"]):
                    self._scheduler.cancel(
                        params["id"],
                    )

            # 连续空行或取消通知也必须让出事件循环。
            await asyncio.sleep(0)

        return None

    def _receive(
        self,
        request: _Input,
    ) -> None:
        """将输入结果转换为调度操作或协议响应。"""
        if request is None:
            self._stop()

        elif isinstance(request, RpcCode):
            self._reply(
                None,
                request,
                rejected=True,
                holds=False,
            )

        else:
            self._accept(request)

    async def _write(
        self,
        frame: _Frame,
    ) -> None:
        """独占一次完整协议写入。"""
        # 已排队但尚未写入的取消事件可以丢弃。
        if frame.ack is not None and frame.ack.cancelled():
            return

        # 从这里开始，业务任务取消不会取消当前写入任务。
        await self._io.write_line(
            frame.payload,
        )

    def _collect_ready(self) -> None:
        """确认已经完成的写入，并收取业务任务结果。"""
        if self._writing is not None and self._writing.done():
            # 必须先检查写入结果，失败时不能释放请求 ID。
            self._writing.result()

            self._writing = None

            frame = self._out.popleft()

            if frame.ack is not None and not frame.ack.done():
                frame.ack.set_result(None)

        for uid, result in self._scheduler.take_ready():
            self._reply(
                uid,
                result,
            )

    def _start_io(self) -> None:
        """保证最多一个读取任务和一个写入任务。"""
        if self._writing is None:
            while self._out:
                frame = self._out[0]

                if frame.ack is None or not frame.ack.cancelled():
                    self._writing = asyncio.create_task(
                        self._write(frame),
                        name="stdio.write",
                        eager_start=False,
                    )
                    break

                # 尚未开始写入，所属请求已经取消。
                self._out.popleft()

        # 仍有可取消任务时必须继续接收输入。
        # 没有在途业务时先交付已经生成的响应，
        # 保留快速响应写失败后不预读下一行的行为。
        if self._timer is None and self._reading is None and (self._scheduler.tasks or not self._out):
            self._reading = asyncio.create_task(
                self._read(),
                name="stdio.read",
                eager_start=False,
            )

    async def _wait(self) -> None:
        """等待输入、输出、流式事件或业务任务中的任意进展。"""
        if self._wake.done():
            self._wake = asyncio.get_running_loop().create_future()

        io = tuple(
            task
            for task in (
                self._reading,
                self._writing,
            )
            if task is not None
        )

        await asyncio.wait(
            (
                self._wake,
                *io,
                *self._scheduler.tasks,
            ),
            return_when=asyncio.FIRST_COMPLETED,
        )

    async def _abort(
        self,
        primary: BaseException,
    ) -> None:
        """异常断开时终止读写，并等待所有请求释放资源。"""
        self._failed = True

        io = [
            task
            for task in (
                self._reading,
                self._writing,
            )
            if task is not None
        ]

        for task in io:
            task.cancel()

        self._scheduler.cancel_all()

        closing = asyncio.gather(
            *io,
            self._scheduler.close(),
            return_exceptions=True,
        )

        results = await wait_for_cleanup(
            closing,
            primary=primary,
        )

        for error in results:
            if isinstance(error, Exception) and error is not primary:
                primary.add_note(f"连接清理失败（{type(error).__name__}）")

        self._out.clear()

    async def run(self) -> None:
        """正常结束时排空结果，连接失败时等待所有任务退出。"""
        try:
            while True:
                self._collect_ready()

                if self._reading is not None and self._reading.done():
                    self._receive(
                        self._reading.result(),
                    )

                    self._reading = None

                    # 允许新任务开始执行。
                    # 快速完成的请求可以立即进入响应队列。
                    await asyncio.sleep(0)

                    self._collect_ready()

                self._start_io()

                if self._timer is not None and not self._scheduler.tasks and not self._out:
                    break

                await self._wait()

            # 到达这里时，已经没有普通输出任务。
            # 关闭确认必须是最后一条协议响应。
            if self._shutdown is not None and not self._shutdown.notification:
                await self._io.write_line(
                    encode_response(
                        self._shutdown.request_id,
                        {},
                    )
                )

        except BaseException as exc:
            await self._abort(exc)
            raise

        finally:
            if self._timer is not None:
                self._timer.cancel()


async def serve(
    transport: Transport,
    *,
    handler: Handler,
    limits: Limits | None = None,
) -> None:
    """服务一条连接，结束时不遗留读写或业务任务。"""
    connection = _Connection(
        transport,
        handler,
        limits or Limits(),
    )

    await connection.run()
