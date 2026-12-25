"""为独立进程统一处理日志、应用生命周期、退出码和未处理异常。"""

import asyncio
import logging
import os
import signal
import sys
import threading
from collections.abc import Awaitable, Callable, Mapping
from types import FrameType, TracebackType

from app.bootstrap.application import Application
from app.bootstrap.build import StartupError, StartupStage, load_startup_settings, open_application
from app.bootstrap.diagnostics import startup_diagnostic
from app.bootstrap.logging import configure_logging
from app.config.settings import Settings
from app.errors.base import AppError
from app.inference.chat_completions import model_warning_policy
from app.runtime.codes import RuntimeCode
from app.runtime.resources import wait_for_resource_cleanup

type Entry = Callable[[Application], int | Awaitable[int]]


_STARTUP_EVENTS: dict[StartupStage, str] = {
    "data_dir": "runtime.data_dir_failed",
    "config": "config.load_failed",
    "database_open": "database.open_failed",
    "database_schema": "database.schema_failed",
}


class _ApplicationScope:
    """允许信号取消入口任务，已经开始的应用清理必须完整执行。"""

    def __init__(self, settings: Settings, environment: Mapping[str, str]) -> None:
        self._scope = open_application(settings, environment=environment)

    async def __aenter__(self) -> Application:
        return await self._scope.__aenter__()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        closing = asyncio.create_task(self._scope.__aexit__(exc_type, exc, tb))
        await wait_for_resource_cleanup(
            closing,
            name="application",
            primary=exc,
        )


async def _run_entry(settings: Settings, entry: Entry, environment: Mapping[str, str]) -> int:
    # SIGINT 由 asyncio.run 负责。仅在独立 POSIX 主线程接管默认 SIGTERM。
    loop = asyncio.get_running_loop()
    owner = asyncio.current_task()
    terminating = False

    def terminate(_number: int, _frame: FrameType | None) -> None:
        nonlocal terminating

        if not terminating and owner is not None:
            terminating = True

            if not owner.cancelling():
                loop.call_soon_threadsafe(owner.cancel)

    install = (
        os.name == "posix"
        and threading.current_thread() is threading.main_thread()
        and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
    )

    if install:
        signal.signal(signal.SIGTERM, terminate)

    try:
        async with _ApplicationScope(settings, environment) as app:
            # 保留短同步入口。标准流读写一律走异步入口。
            result = entry(app)
            return result if isinstance(result, int) else await result

    except asyncio.CancelledError:
        if terminating:
            return 143

        raise

    finally:
        if install:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)


def run_process(
    name: str,
    entry: Entry,
    *,
    environment: Mapping[str, str],
    report_error: Callable[[AppError], bool] | None = None,
) -> int:
    """独占事件循环。report_error 返回 True 表示入口已记录异常，无须再次记录。"""
    logger = logging.getLogger(f"app.{name}")
    app_logger = configure_logging(sys.stderr)

    try:
        settings = load_startup_settings()
        app_logger.setLevel(settings.logging.level)

        with model_warning_policy():
            return asyncio.run(_run_entry(settings, entry, environment))

    except KeyboardInterrupt:
        return 130

    except StartupError as exc:
        cause = exc.__cause__ if exc.__cause__ is not None else exc
        event = _STARTUP_EVENTS[exc.stage]
        diagnostic = startup_diagnostic(cause)

    except AppError as exc:
        if report_error is not None and report_error(exc):
            return 1

        cause = exc
        event = f"{name}.application_failed"
        diagnostic = exc.error

    except Exception as exc:
        cause = exc
        event = f"{name}.unexpected_error"
        diagnostic = RuntimeCode.UNEXPECTED

    # 只记录固定诊断和异常类型，避免输出内部详情和异常链。
    logger.error(event, extra={"error_type": type(cause).__name__, "diagnostic": diagnostic})
    return 1
