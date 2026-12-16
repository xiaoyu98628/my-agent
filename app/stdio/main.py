"""管理 stdio 子进程的启动和退出。"""

import logging
import os
import sys

from app.bootstrap.build import StartupError, load_startup_settings
from app.bootstrap.logging import configure_logging
from app.stdio.server import MessageTooLargeError, serve

_logger = logging.getLogger("app.stdio")


def _run(app_logger: logging.Logger) -> int:
    settings = load_startup_settings()
    app_logger.setLevel(settings.logging.level)
    _logger.debug("stdio.started")

    try:
        serve(sys.stdin.buffer, sys.stdout.buffer, app_name=settings.app.name)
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
        _logger.error("stdio.io_failed", extra={"error_type": type(exc).__name__})
        return 1

    _logger.debug("stdio.eof")
    return 0


def main() -> int:
    """初始化日志，统一处理启动失败和未预期的进程错误。"""
    app_logger = configure_logging(sys.stderr)

    try:
        return _run(app_logger)
    except StartupError as exc:
        event = "runtime.data_dir_failed" if exc.stage == "data_dir" else "config.load_failed"
        cause = exc.__cause__ if exc.__cause__ is not None else exc

        _logger.error(event, extra={"error_type": type(cause).__name__})
        return 1
    except Exception as exc:
        _logger.error("stdio.unexpected_error", extra={"error_type": type(exc).__name__})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
