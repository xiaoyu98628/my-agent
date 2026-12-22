"""为独立进程统一处理日志、应用生命周期、退出码和未处理异常。"""

import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable, Mapping
from contextlib import ExitStack

from app.bootstrap.build import (
    StartupError,
    StartupStage,
    load_startup_settings,
    open_application,
)
from app.bootstrap.diagnostics import startup_diagnostic
from app.bootstrap.logging import configure_logging
from app.errors.base import AppError
from app.runtime.application import Application
from app.runtime.codes import RuntimeCode

type Entry = Callable[[Application], int | Awaitable[int]]


_STARTUP_EVENTS: dict[StartupStage, str] = {
    "data_dir": "runtime.data_dir_failed",
    "config": "config.load_failed",
    "database_open": "database.open_failed",
    "database_schema": "database.schema_failed",
}


def run_process(
    name: str,
    entry: Entry,
    *,
    environment: Mapping[str, str],
) -> int:
    """运行独占事件循环的进程入口。已有事件循环的宿主直接使用 open_application。"""
    logger = logging.getLogger(f"app.{name}")

    app_logger = configure_logging(sys.stderr)

    try:
        settings = load_startup_settings()

        app_logger.setLevel(settings.logging.level)

        # 同步入口可在主线程阻塞读写。
        # 异步入口和资源的进入、退出共用同一事件循环。
        with asyncio.Runner() as runner, ExitStack() as stack:
            scope = open_application(
                settings,
                environment=environment,
            )

            app = runner.run(scope.__aenter__())

            # 将入口异常传回应用上下文，在关闭事件循环前释放资源。
            stack.push(lambda *exc: runner.run(scope.__aexit__(*exc)))

            result = entry(app)

            if isinstance(result, int):
                return result

            return runner.run(result)

    except StartupError as exc:
        cause = exc.__cause__ if exc.__cause__ is not None else exc

        logger.error(
            _STARTUP_EVENTS[exc.stage],
            extra={
                "error_type": type(cause).__name__,
                "diagnostic": startup_diagnostic(cause),
            },
        )

        return 1

    except AppError as exc:
        # 仅记录应用定义的固定诊断，避免输出异常详情、参数和异常链。
        logger.error(
            f"{name}.application_failed",
            extra={
                "error_type": type(exc).__name__,
                "diagnostic": exc.error,
            },
        )

        return 1

    except KeyboardInterrupt:
        return 130

    except Exception as exc:
        logger.error(
            f"{name}.unexpected_error",
            extra={
                "error_type": type(exc).__name__,
                "diagnostic": RuntimeCode.UNEXPECTED,
            },
        )

        return 1
