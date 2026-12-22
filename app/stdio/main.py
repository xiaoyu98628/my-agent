"""连接进程标准流，记录传输失败并决定退出码。"""

import logging
import os
import sys

from app.bootstrap.runner import run_process
from app.stdio.codes import StdioCode
from app.stdio.errors import StdioError
from app.stdio.server import serve

_logger = logging.getLogger("app.stdio")


def _discard_output() -> None:
    # 输出失败后，防止解释器退出时再次向失效的管道刷新缓冲区。
    try:
        with open(os.devnull, "wb") as sink:
            os.dup2(
                sink.fileno(),
                sys.stdout.fileno(),
            )

    except (OSError, ValueError) as exc:
        _logger.warning(
            "stdio.redirect_failed",
            extra={
                "error_type": type(exc).__name__,
            },
        )


def _serve(app_name: str) -> int:
    _logger.debug("stdio.started")

    try:
        serve(
            sys.stdin.buffer,
            sys.stdout.buffer,
            app_name=app_name,
        )

    except StdioError as exc:
        if exc.error in (
            StdioCode.OUTPUT_CLOSED,
            StdioCode.WRITE_FAILED,
        ):
            _discard_output()

        # 保留原有事件名，用错误码区分读取失败和写入失败。
        event = (
            "stdio.io_failed"
            if exc.error
            in (
                StdioCode.READ_FAILED,
                StdioCode.WRITE_FAILED,
            )
            else exc.code
        )

        cause = exc.__cause__ if exc.__cause__ is not None else exc

        _logger.error(
            event,
            extra={
                "error_type": type(cause).__name__,
                "diagnostic": exc.error,
            },
        )

        return 1

    _logger.debug("stdio.eof")

    return 0


def main() -> int:
    """以当前用户的进程环境启动本地 stdio 服务。"""
    return run_process(
        "stdio",
        lambda app: _serve(app.name),
        environment=os.environ,
    )


if __name__ == "__main__":
    raise SystemExit(main())
