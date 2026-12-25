"""为一次 Chat Completions 请求限定目标、认证头和响应生命周期。"""

import asyncio
from collections.abc import AsyncIterator
from types import TracebackType

import httpx
from pydantic import SecretStr

from app.inference.codes import InferenceCode
from app.inference.errors import InferenceError
from app.model_provider.model_types import AuthorizedRuntime, PreparedRuntime
from app.runtime.resources import wait_for_resource_cleanup


def chat_completions_url(
    prepared: PreparedRuntime,
) -> httpx.URL:
    """解析请求目标，并在读取凭据前检查传输协议。"""
    config = prepared.provider.config

    try:
        url = httpx.URL(config.base_url.rstrip("/") + "/chat/completions")

    except httpx.InvalidURL:
        raise InferenceError(
            InferenceCode.INVALID,
        ) from None

    if config.auth_type == "api_key" and url.scheme != "https":
        raise InferenceError(InferenceCode.INVALID)

    return url


class ChatTransport(httpx.AsyncBaseTransport):
    """借用应用连接池。绑定本次授权之前禁止发送，包括匿名请求。"""

    def __init__(
        self,
        pool: httpx.AsyncBaseTransport,
        prepared: PreparedRuntime,
    ) -> None:
        self._pool = pool
        self._prepared = prepared
        self._url = chat_completions_url(prepared)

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

    async def handle_async_request(
        self,
        request: httpx.Request,
    ) -> httpx.Response:
        """重建出站请求，隔离 SDK 默认认证、组织和自定义请求头。"""
        if self._runtime is None:
            raise InferenceError(InferenceCode.AUTH)

        if request.method != "POST" or request.url != self._url or self._sent:
            raise InferenceError(InferenceCode.INVALID)

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }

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

        # 在第一次等待前占用发送机会。
        # 请求失败或取消后也禁止自动重复发送。
        self._sent = True

        self._response = await self._pool.handle_async_request(
            wire,
        )

        # HTTPX 会在等待底层关闭前将响应标记为已关闭。
        # 因此必须在响应交给 SDK 之前保护底层释放过程。
        if isinstance(
            self._response.stream,
            httpx.AsyncByteStream,
        ):
            self._response.stream = _ResponseStream(
                self._response.stream,
            )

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
        """释放本次响应，并保留已经产生的模型调用异常。"""
        try:
            await self.aclose()

        except (Exception, asyncio.CancelledError) as cleanup:
            # 正常退出或主动关闭生成器时，由外层决定关闭失败的语义。
            if exc_value is None or isinstance(exc_value, GeneratorExit):
                raise

            exc_value.add_note(f"模型响应关闭失败（{type(cleanup).__name__}）")


class _ResponseStream(httpx.AsyncByteStream):
    """保护单次 HTTP 响应流的释放过程，避免取消中断底层资源清理。"""

    def __init__(
        self,
        source: httpx.AsyncByteStream,
    ) -> None:
        self._source = source
        self._closing: asyncio.Task[None] | None = None

    def __aiter__(self) -> AsyncIterator[bytes]:
        """直接消费底层响应，不额外缓存分片。"""
        return self._source.__aiter__()

    async def aclose(self) -> None:
        """只启动一次关闭操作，等待释放完成后再传播取消。"""
        if self._closing is None:
            self._closing = asyncio.create_task(
                self._source.aclose(),
                name="inference.close",
            )

        await wait_for_resource_cleanup(
            self._closing,
            name="http_response",
        )
