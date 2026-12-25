"""连接进程标准流，记录传输失败并决定退出码。"""

import logging
import os
import sys

from app.bootstrap.application import Application
from app.bootstrap.runner import run_process
from app.errors.base import AppError
from app.stdio.codes import StdioCode
from app.stdio.errors import StdioError
from app.stdio.methods import build_methods
from app.stdio.router import Router
from app.stdio.server import serve
from app.stdio.transport import open_stdio

_logger = logging.getLogger("app.stdio")


def _discard_output() -> None:
    # 输出失败后，防止解释器退出时再次向失效的管道刷新缓冲区。
    try:
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
    except (OSError, ValueError) as exc:
        _logger.warning("stdio.redirect_failed", extra={"error_type": type(exc).__name__})


def _report_error(
    exc: AppError,
) -> bool:
    """记录连接级错误，输出已经损坏时禁止再次刷新原管道。"""
    if not isinstance(exc, StdioError):
        return False

    if exc.error in (
        StdioCode.OUTPUT_CLOSED,
        StdioCode.WRITE_FAILED,
        StdioCode.OUTPUT_BACKLOG,
    ):
        _discard_output()

    if exc.error in (
        StdioCode.READ_FAILED,
        StdioCode.WRITE_FAILED,
    ):
        event = "stdio.io_failed"

    else:
        event = exc.code

    cause = exc.__cause__ if exc.__cause__ is not None else exc

    _logger.error(
        event,
        extra={
            "error_type": type(cause).__name__,
            "diagnostic": exc.error,
        },
    )

    return True


async def _serve(app: Application) -> int:
    handlers = build_methods(
        workspaces=app.workspaces,
        credentials=app.credentials,
        providers=app.providers,
        models=app.models,
        inference=app.inference,
    )

    router = Router(
        app_name=app.name,
        handlers=handlers,
    )

    async with open_stdio(
        sys.stdin.buffer,
        sys.stdout.buffer,
    ) as transport:
        _logger.debug("stdio.started")

        await serve(
            transport,
            handler=router.dispatch,
        )

    _logger.debug("stdio.stopped")

    return 0


def main() -> int:
    """以当前用户的进程环境启动本地 stdio 服务。"""
    return run_process("stdio", _serve, environment=os.environ, report_error=_report_error)


if __name__ == "__main__":
    raise SystemExit(main())
