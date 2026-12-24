"""为独立进程统一处理日志、应用生命周期、退出码和未处理异常。"""

import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable, Mapping
from contextlib import ExitStack

from app.bootstrap.application import Application
from app.bootstrap.build import StartupError, StartupStage, load_startup_settings, open_application
from app.bootstrap.diagnostics import startup_diagnostic
from app.bootstrap.logging import configure_logging
from app.errors.base import AppError
from app.runtime.codes import RuntimeCode

type Entry = Callable[[Application], int | Awaitable[int]]


_STARTUP_EVENTS: dict[StartupStage, str] = {
    "data_dir": "runtime.data_dir_failed",
    "config": "config.load_failed",
    "database_open": "database.open_failed",
    "database_schema": "database.schema_failed",
}


def run_process(name: str, entry: Entry, *, environment: Mapping[str, str]) -> int:
    """运行独占事件循环的进程入口。已有事件循环的宿主直接使用 open_application。"""
    logger = logging.getLogger(f"app.{name}")
    app_logger = configure_logging(sys.stderr)

    try:
        settings = load_startup_settings()
        app_logger.setLevel(settings.logging.level)

        # 同步入口可在主线程阻塞读写。
        # 异步入口和资源的进入、退出共用同一事件循环。
        with asyncio.Runner() as runner, ExitStack() as stack:
            scope = open_application(settings, environment=environment)

            app = runner.run(scope.__aenter__())

            # 将入口异常传回应用上下文，在关闭事件循环前释放资源。
            stack.push(lambda *exc: runner.run(scope.__aexit__(*exc)))

            result = entry(app)
            if isinstance(result, int):
                return result

            return runner.run(result)
    except KeyboardInterrupt:
        return 130
    except StartupError as exc:
        cause = exc.__cause__ if exc.__cause__ is not None else exc
        event = _STARTUP_EVENTS[exc.stage]
        diagnostic = startup_diagnostic(cause)
    except AppError as exc:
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
