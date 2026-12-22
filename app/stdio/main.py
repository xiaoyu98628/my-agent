"""连接标准输入输出，处理 stdio 专属的传输错误。"""

import logging
import os
import sys

from app.bootstrap.runner import run_process
from app.stdio.server import MessageTooLargeError, serve

_logger = logging.getLogger("app.stdio")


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


def main() -> int:
    """以当前用户的进程环境启动本地 stdio 服务。"""
    return run_process("stdio", lambda app: _serve(app.name), environment=os.environ)


if __name__ == "__main__":
    raise SystemExit(main())
