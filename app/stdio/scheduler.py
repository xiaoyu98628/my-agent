"""在单条连接内限制并发、跟踪请求标识并区分三种取消来源。"""

import asyncio
import logging
import math
from dataclasses import dataclass

from app.errors.base import AppError
from app.runtime.resources import (
    DEFAULT_CLEANUP_WARNING_SECONDS,
    wait_for_cleanup,
)
from app.stdio.codes import RpcCode, StdioCode
from app.stdio.protocol import (
    Handler,
    Request,
    RequestId,
    Result,
)

_logger = logging.getLogger(__name__)

_CLEANUP_WARNING_SECONDS = DEFAULT_CLEANUP_WARNING_SECONDS


@dataclass(frozen=True, slots=True, kw_only=True)
class Limits:
    """定义单连接的并发上限和取消时限，时间单位为秒。

    request_timeout 到期后请求取消对应任务。
    drain_timeout 到期后请求取消所有剩余任务。
    已经开始的异步资源清理仍会等待完成，实际退出时间可能超过上述时限。
    """

    max_in_flight: int = 16
    request_timeout: float = 60.0
    drain_timeout: float = 5.0

    def __post_init__(self) -> None:
        if type(self.max_in_flight) is not int or self.max_in_flight < 1:
            raise ValueError("并发上限必须为正整数")

        for seconds in (self.request_timeout, self.drain_timeout):
            if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
                raise ValueError("时限必须为有限正数")


async def _execute(request: Request, handler: Handler) -> Result:
    # 普通业务错误只影响一次调用。取消和进程控制异常需要由任务所有者处理。
    try:
        return await handler(request)
    except MemoryError:
        raise
    except Exception as exc:
        code = exc.error if isinstance(exc, AppError) else StdioCode.REQUEST_FAILED
        _logger.error(
            "stdio.request_failed",
            extra={"error_type": type(exc).__name__, "diagnostic": code},
        )
        return RpcCode.INTERNAL_ERROR


@dataclass(slots=True)
class _Pending:
    request: Request
    timer: asyncio.TimerHandle
    reason: RpcCode | None = None


class Scheduler:
    """管理单连接请求和取消原因。

    所有方法均在连接所属事件循环中调用。
    请求任务只返回业务结果，不拥有标准输出。
    任务结果由连接收取，最终响应交付前的 ID 保留由连接负责。
    """

    def __init__(self, handler: Handler, limits: Limits) -> None:
        self._handler = handler
        self._limits = limits
        self._pending: dict[asyncio.Task[Result], _Pending] = {}

    @property
    def tasks(self) -> tuple[asyncio.Task[Result], ...]:
        """返回当前这一轮需要等候的有限任务快照。"""
        return tuple(self._pending)

    def contains(self, request_id: RequestId) -> bool:
        """通知不占用请求标识，显式 null 仍需独占。"""
        return self._find(request_id) is not None

    def _find(self, request_id: RequestId) -> asyncio.Task[Result] | None:
        for task, pending in self._pending.items():
            request = pending.request
            if not request.notification and request.request_id == request_id:
                return task

        return None

    def start(self, request: Request) -> bool:
        """容量不足时立即拒绝，不创建排队等待信号量的任务。"""
        if len(self._pending) >= self._limits.max_in_flight:
            return False

        task = asyncio.create_task(
            _execute(request, self._handler),
            name="stdio.request",
            eager_start=False,
        )
        loop = asyncio.get_running_loop()
        timer = loop.call_later(self._limits.request_timeout, self._cancel, task, RpcCode.TIMEOUT)
        self._pending[task] = _Pending(request=request, timer=timer)
        return True

    def cancel(self, request_id: RequestId) -> None:
        """只请求取消一次。已完成的任务保留原结果。"""
        task = self._find(request_id)
        if task is not None:
            self._cancel(task, RpcCode.CANCELLED)

    def _cancel(
        self,
        task: asyncio.Task[Result],
        reason: RpcCode,
    ) -> None:
        """只记录第一次有效取消，避免重复取消打断异步清理。"""
        pending = self._pending.get(task)

        if pending is None or task.done() or task.cancelling() or pending.reason is not None:
            return

        pending.timer.cancel()

        if not task.cancel():
            return

        pending.reason = reason

        # 取消仅表示开始退出。
        # 清理过慢时发出诊断，不再次取消资源释放过程。
        loop = asyncio.get_running_loop()

        warning = loop.call_later(
            _CLEANUP_WARNING_SECONDS,
            self._warn_cleanup,
            task,
        )

        task.add_done_callback(lambda _: warning.cancel())

    @staticmethod
    def _warn_cleanup(
        task: asyncio.Task[Result],
    ) -> None:
        """只记录固定事件，不输出请求内容、凭据或原始异常。"""
        if not task.done():
            _logger.warning("stdio.request_cleanup_slow")

    def take_ready(self) -> list[tuple[RequestId, Result]]:
        """由所有者收取结果，即使任务在首次运行前被取消也能产生一次响应。"""
        replies: list[tuple[RequestId, Result]] = []
        for task in self.tasks:
            if not task.done():
                continue

            pending = self._pending.pop(task)
            pending.timer.cancel()
            if pending.reason is not None and task.cancelled():
                result = pending.reason
            else:
                # 处理器可能已完成不可逆操作并正常返回，此时保留实际结果。
                result = task.result()

            if not pending.request.notification:
                replies.append((pending.request.request_id, result))

        return replies

    def cancel_all(self) -> None:
        """宽限期结束，通知所有未完成的任务协作退出。"""
        for task in self.tasks:
            self._cancel(task, RpcCode.CANCELLED)

    async def close(self) -> None:
        """连接中止时取消并等待所有未完成的请求。"""
        self.cancel_all()

        if not self._pending:
            return

        for pending in self._pending.values():
            pending.timer.cancel()

        try:
            joined = asyncio.gather(
                *self.tasks,
                return_exceptions=True,
            )

            await wait_for_cleanup(joined)

        finally:
            self._pending.clear()
