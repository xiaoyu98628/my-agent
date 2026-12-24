"""把运行配置映射到 LangChain 的 Chat Completions 客户端。"""

from collections.abc import AsyncGenerator, Generator, Sequence
from contextlib import contextmanager
from types import TracebackType

import httpx
import openai
from langchain_core.exceptions import IncompleteStreamError, ModelRefusalError
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_openai import ChatOpenAI
from langsmith import tracing_context

from app.inference.codes import InferenceCode
from app.inference.errors import InferenceError
from app.model_provider.model_types import ModelRuntimeConfig
from app.model_provider.parameters import ModelParameters


class _Transport(httpx.AsyncBaseTransport):
    """借用连接池，限定请求目标、认证头和单次响应的生命周期。"""

    def __init__(self, pool: httpx.AsyncBaseTransport, runtime: ModelRuntimeConfig) -> None:
        self._pool = pool
        self._url = httpx.URL(runtime.provider.config.base_url.rstrip("/") + "/chat/completions")
        self._key = runtime.api_key

        if self._key is not None:
            key = self._key.get_secret_value()

            if not key or not key.isascii() or not key.isprintable() or " " in key:
                raise InferenceError(InferenceCode.AUTH)

        self._response: httpx.Response | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method != "POST" or request.url != self._url:
            raise InferenceError(InferenceCode.INVALID)

        # SDK 可能读取进程环境中的组织、认证和自定义头，只发送本次配置允许的头。
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}

        if self._key is not None:
            headers["Authorization"] = f"Bearer {self._key.get_secret_value()}"

        wire = httpx.Request("POST", self._url, headers=headers, content=request.content, extensions=request.extensions)

        self._response = await self._pool.handle_async_request(wire)

        return self._response

    async def aclose(self) -> None:
        # 消费方可能只读取了首个分片，此时仍须立即释放底层连接。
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


async def _placeholder() -> str:
    # 仅初始化异步 SDK。真实凭据由传输层按本次快照写入。
    return "unused"


def _build(runtime: ModelRuntimeConfig, http: httpx.AsyncClient) -> ChatOpenAI:
    params = runtime.parameters or ModelParameters(version=1)
    reasoning = params.reasoning

    if params.top_k is not None or (reasoning and reasoning.budget_tokens is not None):
        raise InferenceError(InferenceCode.UNSUPPORTED)

    chat = ChatOpenAI(
        model=runtime.model.config.remote_model_id,
        base_url=runtime.provider.config.base_url.rstrip("/"),
        api_key=_placeholder,
        http_async_client=http,
        openai_proxy="",
        http_socket_options=(),
        use_responses_api=False,
        cache=False,
        verbose=False,
        max_retries=0,
        timeout=httpx.Timeout(60, connect=10),
        stream_chunk_timeout=60,
        require_finish_signal=True,
        stream_usage=True,
        output_version="v0",
        temperature=params.temperature,
        top_p=params.top_p,
        max_completion_tokens=params.max_tokens,
        frequency_penalty=params.frequency_penalty,
        presence_penalty=params.presence_penalty,
        seed=params.seed,
        stop_sequences=list(params.stop) if params.stop else None,
        reasoning_effort=reasoning.effort if reasoning else None,
    )

    # LangChain 可能按模型名移除显式设置的温度，不能静默改用默认值。
    if chat.temperature != params.temperature:
        raise InferenceError(InferenceCode.UNSUPPORTED)

    return chat


@contextmanager
def _sdk_call() -> Generator[None]:
    # 响应解析可能带出原始报文，异常转换只包住 SDK，不包住调用方的消费逻辑。
    try:
        with tracing_context(enabled=False):
            yield
    except openai.APITimeoutError, httpx.TimeoutException, TimeoutError:
        raise InferenceError(InferenceCode.TIMEOUT) from None
    except openai.AuthenticationError:
        raise InferenceError(InferenceCode.AUTH) from None
    except openai.PermissionDeniedError:
        raise InferenceError(InferenceCode.DENIED) from None
    except openai.RateLimitError:
        raise InferenceError(InferenceCode.LIMIT) from None
    except openai.BadRequestError, openai.UnprocessableEntityError:
        raise InferenceError(InferenceCode.INVALID) from None
    except IncompleteStreamError:
        raise InferenceError(InferenceCode.INCOMPLETE) from None
    except ModelRefusalError:
        raise InferenceError(InferenceCode.REFUSED) from None
    except openai.OpenAIError, httpx.HTTPError:
        raise InferenceError(InferenceCode.UNAVAILABLE) from None
    except ValueError, KeyError, TypeError, IndexError, AttributeError:
        raise InferenceError(InferenceCode.RESPONSE) from None


def _check_response(message: AIMessage) -> None:
    """只接受正常结束的文本回复，允许流中间分片和独立用量分片。"""
    if not isinstance(message, AIMessage):
        raise InferenceError(InferenceCode.RESPONSE)

    if message.additional_kwargs.get("refusal"):
        raise InferenceError(InferenceCode.REFUSED)

    if (
        not isinstance(message.content, str)
        or message.tool_calls
        or message.invalid_tool_calls
        or message.additional_kwargs.get("function_call") is not None
    ):
        raise InferenceError(InferenceCode.UNSUPPORTED)

    reason = message.response_metadata.get("finish_reason")

    if reason == "stop" or (reason is None and isinstance(message, AIMessageChunk)):
        return

    if reason == "length" or reason is None:
        raise InferenceError(InferenceCode.INCOMPLETE)

    if reason == "content_filter":
        raise InferenceError(InferenceCode.REFUSED)

    if reason in ("tool_calls", "function_call"):
        raise InferenceError(InferenceCode.UNSUPPORTED)

    raise InferenceError(InferenceCode.RESPONSE)


async def ainvoke(
    runtime: ModelRuntimeConfig, pool: httpx.AsyncBaseTransport, messages: Sequence[BaseMessage]
) -> AIMessage:
    """执行一次 Chat Completions 请求。"""
    async with httpx.AsyncClient(transport=_Transport(pool, runtime), trust_env=False) as http:
        with _sdk_call():
            chat = _build(runtime, http)
            reply = await chat.ainvoke(messages)

        _check_response(reply)

        return reply


async def astream(
    runtime: ModelRuntimeConfig, pool: httpx.AsyncBaseTransport, messages: Sequence[BaseMessage]
) -> AsyncGenerator[AIMessageChunk]:
    """逐片读取，保留结束原因之后可能出现的用量分片。"""
    async with httpx.AsyncClient(transport=_Transport(pool, runtime), trust_env=False) as http:
        with _sdk_call():
            chat = _build(runtime, http)
            source = chat.astream(messages)

        has_text = False
        stopped = False

        try:
            while True:
                with _sdk_call():
                    chunk = await anext(source, None)

                if chunk is None:
                    return

                _check_response(chunk)
                reason = chunk.response_metadata.get("finish_reason")

                # 结束后的用量和空尾片仍需读取，不能再接收正文或重复结束信号。
                if stopped and (chunk.content or reason is not None):
                    raise InferenceError(InferenceCode.RESPONSE)

                has_text = has_text or bool(chunk.content)

                if reason == "stop":
                    # LangChain 可能丢弃 delta.refusal。没有正文时无法确认收到有效文本。
                    if not has_text:
                        raise InferenceError(InferenceCode.RESPONSE)

                    stopped = True

                yield chunk
        finally:
            if isinstance(source, AsyncGenerator):
                await source.aclose()
