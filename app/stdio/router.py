"""分发普通 RPC 请求，并在协议边界转换已知业务异常。"""

from collections.abc import Mapping

from app.errors.base import AppError
from app.stdio.codes import RpcCode
from app.stdio.error_mapping import application_error
from app.stdio.methods import Method
from app.stdio.protocol import Handler, Request, Result


class Router:
    """只分发已注册的方法，连接控制由服务循环独立负责。"""

    def __init__(
        self,
        *,
        app_name: str,
        handlers: Mapping[Method, Handler] | None = None,
    ) -> None:
        self._app_name = app_name
        self._handlers = dict(handlers or {})

    async def dispatch(
        self,
        request: Request,
    ) -> Result:
        """处理普通方法，未预期异常继续交给请求调度边界。"""
        try:
            method = Method(request.method)

        except ValueError:
            return RpcCode.METHOD_NOT_FOUND

        if method is Method.INFO:
            if request.params != {}:
                return RpcCode.INVALID_PARAMS

            return {
                "name": self._app_name,
            }

        # 管理操作和模型调用必须具有请求标识。
        # 禁止无响应通知触发配置修改和可能产生费用的请求。
        if request.notification:
            return RpcCode.INVALID_REQUEST

        handler = self._handlers.get(method)

        if handler is None:
            return RpcCode.METHOD_NOT_FOUND

        if not isinstance(request.params, dict):
            return RpcCode.INVALID_PARAMS

        try:
            return await handler(request)

        except AppError as exc:
            failure = application_error(exc)

            if failure is None:
                raise

            return failure
