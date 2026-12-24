"""分发普通 RPC 方法，显式接收处理这些方法所需的依赖。"""

from collections.abc import Awaitable, Callable

from app.stdio.codes import RpcCode
from app.stdio.protocol import Request, Result

type Handler = Callable[[Request], Awaitable[Result]]


class Router:
    """只公开已接入协议的方法，连接控制由服务循环处理。"""

    def __init__(self, *, app_name: str) -> None:
        self._app_name = app_name

    async def dispatch(self, request: Request) -> Result:
        """返回公开结果或协议错误，保留异常给统一的请求边界处理。"""
        if request.method != "system.info":
            return RpcCode.METHOD_NOT_FOUND

        if request.params != {}:
            return RpcCode.INVALID_PARAMS

        return {"name": self._app_name}
