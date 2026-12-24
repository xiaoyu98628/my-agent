"""为一次 Chat Completions 请求限定目标、认证头和响应生命周期。"""

from types import TracebackType

import httpx
from pydantic import SecretStr

from app.inference.codes import InferenceCode
from app.inference.errors import InferenceError
from app.model_provider.model_types import AuthorizedRuntime, PreparedRuntime


class ChatTransport(httpx.AsyncBaseTransport):
    """借用应用连接池。绑定本次授权之前禁止发送，包括匿名请求。"""

    def __init__(
        self,
        pool: httpx.AsyncBaseTransport,
        prepared: PreparedRuntime,
    ) -> None:
        self._pool = pool
        self._prepared = prepared

        try:
            self._url = httpx.URL(prepared.provider.config.base_url.rstrip("/") + "/chat/completions")
        except httpx.InvalidURL:
            raise InferenceError(InferenceCode.INVALID) from None

        # 携带密钥的请求必须在读取凭据前确认使用加密传输。
        if prepared.provider.config.auth_type == "api_key" and self._url.scheme != "https":
            raise InferenceError(InferenceCode.INVALID)

        self._sent = False
        self._runtime: AuthorizedRuntime | None = None
        self._response: httpx.Response | None = None

    def bind(self, runtime: AuthorizedRuntime) -> None:
        """只允许绑定同一份配置快照的授权结果。"""
        if not isinstance(runtime, AuthorizedRuntime) or runtime.prepared is not self._prepared:
            raise InferenceError(InferenceCode.AUTH)

        if self._runtime is not None or self._sent:
            raise InferenceError(InferenceCode.INVALID)

        if isinstance(runtime.auth, SecretStr):
            key = runtime.auth.get_secret_value()
            if not key or not key.isascii() or not key.isprintable() or " " in key:
                raise InferenceError(InferenceCode.AUTH)

        self._runtime = runtime

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """重建出站请求，隔离 SDK 默认认证、组织和自定义请求头。"""
        if self._runtime is None:
            raise InferenceError(InferenceCode.AUTH)

        if request.method != "POST" or request.url != self._url or self._sent:
            raise InferenceError(InferenceCode.INVALID)

        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        auth = self._runtime.auth

        if isinstance(auth, SecretStr):
            headers["Authorization"] = f"Bearer {auth.get_secret_value()}"

        wire = httpx.Request(
            "POST",
            self._url,
            headers=headers,
            content=request.content,
            extensions=request.extensions,
        )
        # 在第一次等待前占用发送机会，失败或取消也不自动重试。
        self._sent = True
        self._response = await self._pool.handle_async_request(wire)

        return self._response

    async def aclose(self) -> None:
        """释放本次响应和授权引用，保留应用共享的连接池。"""
        self._runtime = None

        if self._response is not None:
            await self._response.aclose()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        try:
            await self.aclose()
        except Exception as cleanup:
            # 主动关闭生成器时，交给 ModelClient.stream 处理关闭失败。
            if exc_value is None or isinstance(exc_value, GeneratorExit):
                raise

            exc_value.add_note(f"模型响应关闭失败（{type(cleanup).__name__}）")
