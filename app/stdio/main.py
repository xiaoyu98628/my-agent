"""管理 stdio 子进程的启动和退出。"""

import os
import sys

from app.bootstrap.build import load_startup_settings
from app.stdio.server import MessageTooLargeError, serve


def main() -> int:
    """加载启动配置，服务一个客户端连接，并返回进程退出码。"""
    try:
        settings = load_startup_settings()
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"启动配置加载失败（{type(exc).__name__}）", file=sys.stderr)
        return 1

    try:
        serve(sys.stdin.buffer, sys.stdout.buffer, app_name=settings.app.name)
    except MessageTooLargeError:
        print("请求行超过大小限制，连接已终止", file=sys.stderr)
        return 1
    except BrokenPipeError:
        # 避免解释器退出时再次刷新已经断开的输出管道。
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())

        print("客户端已关闭响应管道", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"stdio 读写失败（{type(exc).__name__}）", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())