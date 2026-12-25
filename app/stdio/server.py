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


class _OutputQueue:
    """由连接事件循环独占。

    已开始写入的帧在交付成功前始终保留在队首。
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._frames: deque[_Frame] = deque()

    def __bool__(self) -> bool:
        return bool(self._frames)

    def holds(self, uid: RequestId) -> bool:
        """判断尚未交付的响应是否保留请求 ID。"""
        return any(frame.holds_id and frame.request_id == uid for frame in self._frames)

    def has_capacity(self, running: int) -> bool:
        """执行中和等待交付的业务请求共同占用容量。"""
        ready = sum(frame.holds_id and not frame.rejected for frame in self._frames)

        return running + ready < self._limit

    def event(
        self,
        payload: bytes,
    ) -> asyncio.Future[None]:
        """加入流式事件，返回对应的写入确认。"""
        if len(payload) > MAX_OUTPUT_BYTES:
            raise ValueError("事件超过协议上限")

        pending = sum(frame.ack is not None for frame in self._frames)

        if pending >= self._limit:
            raise RuntimeError("流式事件超过并发上限")

        ack: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        self._frames.append(
            _Frame(
                payload=payload,
                ack=ack,
            )
        )

        return ack

    def reply(
        self,
        uid: RequestId,
        result: Result,
        *,
        rejected: bool = False,
        holds: bool = True,
    ) -> None:
        """加入最终响应或协议拒绝响应。"""
        if rejected:
            count = sum(frame.rejected for frame in self._frames)

            if count >= _MAX_REJECTIONS:
                raise StdioError(
                    StdioCode.OUTPUT_BACKLOG,
                )

        self._frames.append(
            _Frame(
                payload=encode_response(uid, result),
                request_id=uid,
                holds_id=holds,
                rejected=rejected,
            )
        )

    def next_frame(self) -> _Frame | None:
        """仅在没有写入任务时撤回已经取消的排队事件。"""
        while self._frames:
            frame = self._frames[0]

            if frame.ack is None or not frame.ack.cancelled():
                return frame

            self._frames.popleft()

        return None

    def delivered(self) -> None:
        """写入成功后释放队首帧及其占用的请求 ID。"""
        frame = self._frames.popleft()

        if frame.ack is not None and not frame.ack.done():
            frame.ack.set_result(None)

    def clear(self) -> None:
        """连接中止并等待任务退出后丢弃剩余输出。"""
        self._frames.clear()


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

        self._out = _OutputQueue(
            limits.max_in_flight,
        )

        self._wake: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        self._reading: asyncio.Task[_Input] | None = None
        self._writing: asyncio.Task[None] | None = None

        self._timer: asyncio.TimerHandle | None = None
        self._shutdown: Request | None = None

        self._failed = False

    async def _emit(self, payload: bytes) -> None:
        """提交流式事件，等待连接完成交付。"""
        task = asyncio.current_task()

        if task is None or task not in self._scheduler.tasks:
            raise RuntimeError("只能在当前请求任务中发送事件")

        if self._failed or task.cancelling():
            raise asyncio.CancelledError

        ack = self._out.event(payload)

        if not self._wake.done():
            self._wake.set_result(None)

        # 请求取消会取消正在等待的 ack。
        # 尚未开始写入的帧可据此撤回。
        await ack

    def _stop(
        self,
        request: Request | None = None,
    ) -> None:
        """首次停止请求生效，禁止重置关闭原因和宽限期。"""
        if self._timer is not None:
            return

        self._shutdown = request

        self._timer = asyncio.get_running_loop().call_later(
            self._limits.drain_timeout,
            self._scheduler.cancel_all,
        )

    def _accept(self, request: Request) -> None:
        """检查控制方法、请求 ID 和连接剩余容量。"""
        uid = request.request_id

        if not request.notification and (self._scheduler.contains(uid) or self._out.holds(uid)):
            self._out.reply(
                None,
                RpcCode.INVALID_REQUEST,
                rejected=True,
                holds=False,
            )
            return

        # 合法取消通知已在读取任务中处理。
        # 到达这里的取消方法错误地携带了请求 ID。
        if request.method == ControlMethod.CANCEL:
            self._out.reply(
                uid,
                RpcCode.INVALID_REQUEST,
                rejected=True,
            )
            return

        if request.method == ControlMethod.SHUTDOWN:
            if request.params == {}:
                self._stop(request)

            elif not request.notification:
                self._out.reply(
                    uid,
                    RpcCode.INVALID_PARAMS,
                    rejected=True,
                )

            return

        if self._out.has_capacity(
            len(self._scheduler.tasks),
        ) and self._scheduler.start(
            replace(request, emit=self._emit),
        ):
            return

        if request.notification:
            _logger.warning("stdio.notification_busy")

        else:
            self._out.reply(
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

    def _receive(self, request: _Input) -> None:
        """将读取结果转换为关闭、调度或协议错误。"""
        if request is None:
            self._stop()

        elif isinstance(request, RpcCode):
            self._out.reply(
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
            # 写入失败时连接必须中止，不能提前释放请求 ID。
            self._writing.result()

            self._writing = None

            self._out.delivered()

        for uid, result in self._scheduler.take_ready():
            self._out.reply(
                uid,
                result,
            )

    def _start_io(self) -> None:
        """保证同一连接最多拥有一个读取任务和一个写入任务。"""
        if self._writing is None:
            frame = self._out.next_frame()

            if frame is not None:
                self._writing = asyncio.create_task(
                    self._write(frame),
                    name="stdio.write",
                    eager_start=False,
                )

        # 仍有可取消业务时继续接收输入。
        # 没有在途业务时，优先交付已经生成的响应。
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
