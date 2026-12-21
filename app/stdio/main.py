"""管理 stdio 子进程的启动和退出。"""

import asyncio
import logging
import os
import sys
from contextlib import ExitStack

from app.bootstrap.build import (
    StartupError,
    StartupStage,
    load_startup_settings,
    open_application_database,
)
from app.bootstrap.logging import configure_logging
from app.stdio.server import MessageTooLargeError, serve

_logger = logging.getLogger("app.stdio")

_STARTUP_EVENTS: dict[StartupStage, str] = {
    "data_dir": "runtime.data_dir_failed",
    "config": "config.load_failed",
    "database_open": "database.open_failed",
    "database_schema": "database.schema_failed",
}


def _serve(app_name: str) -> int:
    _logger.debug("stdio.started")

    try:
        serve(
            sys.stdin.buffer,
            sys.stdout.buffer,
            app_name=app_name,
        )
    except MessageTooLargeError:
        _logger.error("stdio.line_too_large")
        return 1
    except BrokenPipeError:
        # 避免解释器退出时再次刷新已经断开的输出管道。
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())

        _logger.error("stdio.output_closed")
        return 1
    except OSError as exc:
        _logger.error(
            "stdio.io_failed",
            extra={"error_type": type(exc).__name__},
        )
        return 1

    _logger.debug("stdio.eof")
    return 0


def _run(app_logger: logging.Logger) -> int:
    settings = load_startup_settings()
    app_logger.setLevel(settings.logging.level)

    # 同步 serve 在主线程读写。数据库的进入和退出使用同一个事件循环。
    with asyncio.Runner() as runner, ExitStack() as stack:
        scope = open_application_database(settings.database)

        runner.run(scope.__aenter__())

        # 将正常退出或原始异常传回异步上下文，
        # 先释放数据库，再关闭事件循环。
        stack.push(lambda *exc: runner.run(scope.__aexit__(*exc)))

        return _serve(settings.app.name)


def main() -> int:
    """初始化日志，统一处理启动失败和未预期的进程错误。"""
    app_logger = configure_logging(sys.stderr)

    try:
        return _run(app_logger)
    except StartupError as exc:
        cause = exc.__cause__ if exc.__cause__ is not None else exc

        _logger.error(
            _STARTUP_EVENTS[exc.stage],
            extra={"error_type": type(cause).__name__},
        )
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        _logger.error(
            "stdio.unexpected_error",
            extra={"error_type": type(exc).__name__},
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
