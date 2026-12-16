"""管理 stdio 子进程的启动和退出。"""

import logging
import os
import sys

from app.bootstrap.build import load_startup_settings
from app.bootstrap.logging import configure_logging
from app.stdio.server import MessageTooLargeError, serve

_logger = logging.getLogger("app.stdio")


def main() -> int:
    """初始化日志和配置，服务一个客户端连接。"""
    app_logger = configure_logging(sys.stderr)

    try:
        settings = load_startup_settings()
    except (OSError, ValueError, RuntimeError) as exc:
        _logger.error("config.load_failed", extra={"error_type": type(exc).__name__})
        return 1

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


if __name__ == "__main__":
    raise SystemExit(main())