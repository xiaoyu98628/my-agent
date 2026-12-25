"""把运行配置映射到 LangChain 的 Chat Completions 客户端。"""

import warnings
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Sequence
from contextlib import aclosing, asynccontextmanager, contextmanager, nullcontext

import httpx
import openai
from langchain_core.exceptions import IncompleteStreamError, ModelRefusalError
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_openai import ChatOpenAI
from langsmith import tracing_context

from app.inference.chat_transport import (
    ChatTransport,
    chat_completions_url,
)
from app.inference.codes import InferenceCode
from app.inference.errors import InferenceError
from app.model_provider.model_types import AuthorizedRuntime, PreparedRuntime
from app.model_provider.parameters import ModelParameters
from app.runtime.resources import preserve_primary_error

type Authorize = Callable[[PreparedRuntime], Awaitable[AuthorizedRuntime]]

_MAX_STREAM_CHUNKS = 65_536

_STATUS_CODES = {
    400: InferenceCode.INVALID,
    401: InferenceCode.AUTH,
    403: InferenceCode.DENIED,
    422: InferenceCode.INVALID,
    429: InferenceCode.LIMIT,
}


def validate(
    prepared: PreparedRuntime,
    *,
    streaming: bool,
) -> None:
    """检查当前文本适配器能够在本地确认的请求条件。"""
    if prepared.provider.config.protocol != "chat_completions":
        raise InferenceError(InferenceCode.UNSUPPORTED)

    chat_completions_url(prepared)

    caps = prepared.model.config.capabilities

    if caps is not None:
        if streaming and caps.streaming is False:
            raise InferenceError(
                InferenceCode.UNSUPPORTED,
            )

        for modalities in (
            caps.input_modalities,
            caps.output_modalities,
        ):
            if modalities is not None and "text" not in modalities:
                raise InferenceError(
                    InferenceCode.UNSUPPORTED,
                )

    params = prepared.parameters

    if params is None:
        return

    if params.top_k is not None:
        raise InferenceError(
            InferenceCode.UNSUPPORTED,
        )

    if params.reasoning is not None and params.reasoning.budget_tokens is not None:
        raise InferenceError(
            InferenceCode.UNSUPPORTED,
        )


async def _placeholder() -> str:
    # 仅初始化异步 SDK。真实凭据由传输层按本次快照写入。
    return "unused"


def _build(prepared: PreparedRuntime, http: httpx.AsyncClient) -> ChatOpenAI:
    params = prepared.parameters or ModelParameters(version=1)
    reasoning = params.reasoning

    chat = ChatOpenAI(
        model=prepared.model.config.remote_model_id,
        base_url=prepared.provider.config.base_url.rstrip("/"),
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
    """转换 SDK 异常，避免原始响应内容进入公开错误。"""
    try:
        with tracing_context(enabled=False):
            yield

    except UserWarning as exc:
        if not str(exc).startswith("Pydantic serializer warnings:"):
            raise

        raise InferenceError(InferenceCode.RESPONSE) from None

    except openai.APITimeoutError, httpx.TimeoutException, TimeoutError:
        raise InferenceError(InferenceCode.TIMEOUT) from None

    except openai.APIStatusError as exc:
        code = _STATUS_CODES.get(
            exc.status_code,
            InferenceCode.UNAVAILABLE,
        )
        raise InferenceError(code) from None

    except IncompleteStreamError:
        raise InferenceError(InferenceCode.INCOMPLETE) from None

    except ModelRefusalError:
        raise InferenceError(InferenceCode.REFUSED) from None

    except openai.OpenAIError, httpx.HTTPError:
        raise InferenceError(InferenceCode.UNAVAILABLE) from None

    except ValueError, KeyError, TypeError, IndexError, AttributeError:
        raise InferenceError(InferenceCode.RESPONSE) from None


@asynccontextmanager
async def _open_chat(
    prepared: PreparedRuntime,
    pool: httpx.AsyncBaseTransport,
    authorize: Authorize,
) -> AsyncGenerator[ChatOpenAI]:
    # 先构造无授权的客户端，确认 SDK 没有丢弃显式参数，再读取凭据。
    transport = ChatTransport(pool, prepared)

    async with httpx.AsyncClient(transport=transport, trust_env=False) as http:
        with _sdk_call():
            chat = _build(prepared, http)

        runtime = await authorize(prepared)
        transport.bind(runtime)

        yield chat


def _check_usage(message: AIMessage) -> None:
    """校验 SDK 归一化后的 Token 用量，允许供应商不提供统计。"""
    usage = message.usage_metadata

    if usage is None:
        return

    counts = (
        usage["input_tokens"],
        usage["output_tokens"],
        usage["total_tokens"],
    )

    for count in counts:
        if type(count) is not int or count < 0:
            raise InferenceError(InferenceCode.RESPONSE)


def _check_response(message: AIMessage, *, had_text: bool = False) -> bool:
    """检查当前消息，返回是否收到正常结束信号。纯空白也是有效正文。"""
    if not isinstance(message, AIMessage):
        raise InferenceError(InferenceCode.RESPONSE)

    metadata = message.response_metadata
    reason = metadata.get("finish_reason")
    normalized = metadata.get("normalized_finish_reason")

    # 流式拒答可能只在最后一个分片上带有归一化结束原因。
    if message.additional_kwargs.get("refusal") or normalized == "refusal" or reason == "content_filter":
        raise InferenceError(InferenceCode.REFUSED)

    if (
        reason in ("tool_calls", "function_call")
        or normalized == "tool_call"
        or message.tool_calls
        or message.invalid_tool_calls
        or message.additional_kwargs.get("function_call") is not None
    ):
        raise InferenceError(InferenceCode.UNSUPPORTED)

    if not isinstance(message.content, str):
        raise InferenceError(InferenceCode.RESPONSE)

    _check_usage(message)

    if reason is None and isinstance(message, AIMessageChunk):
        return False

    if reason is None or reason == "length":
        raise InferenceError(InferenceCode.INCOMPLETE)

    if reason != "stop" or (not had_text and message.content == ""):
        raise InferenceError(InferenceCode.RESPONSE)

    return True


async def ainvoke(
    prepared: PreparedRuntime,
    pool: httpx.AsyncBaseTransport,
    messages: Sequence[BaseMessage],
    *,
    authorize: Authorize,
) -> AIMessage:
    """检查请求并等待完整文本回复。"""
    validate(prepared, streaming=False)

    async with _open_chat(prepared, pool, authorize) as chat:
        with _sdk_call():
            reply = await chat.ainvoke(messages)

        if not _check_response(reply):
            raise InferenceError(InferenceCode.INCOMPLETE)

        # SDK 可能为缺失的用量字段补零或计算总数。
        # 保留响应元数据中的统计信息，字段不完整时不提供汇总用量。
        raw = reply.response_metadata.get("token_usage")

        if isinstance(raw, dict):
            fields = (
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
            )

            if any(raw.get(name) is None for name in fields):
                return reply.model_copy(
                    update={"usage_metadata": None},
                )

        return reply


async def _stream(
    prepared: PreparedRuntime,
    pool: httpx.AsyncBaseTransport,
    messages: Sequence[BaseMessage],
    authorize: Authorize,
) -> AsyncGenerator[AIMessageChunk]:
    async with _open_chat(prepared, pool, authorize) as chat:
        with _sdk_call():
            source = chat.astream(messages)

        has_text = False
        stopped = False

        # SDK 标注返回 AsyncIterator，只有实际提供关闭能力的生成器才主动关闭。
        scope = aclosing(source) if isinstance(source, AsyncGenerator) else nullcontext(source)

        chunk_count = 0

        async with preserve_primary_error(scope, name="模型分片源"):
            while True:
                with _sdk_call():
                    try:
                        chunk = await anext(source, None)

                    except ValueError as exc:
                        if type(exc) is ValueError and exc.args == ("No generation chunks were returned",):
                            raise InferenceError(
                                InferenceCode.INCOMPLETE,
                            ) from None

                        raise

                if chunk is None:
                    if not stopped:
                        raise InferenceError(
                            InferenceCode.INCOMPLETE,
                        )

                    return

                chunk_count += 1

                if chunk_count > _MAX_STREAM_CHUNKS:
                    raise InferenceError(
                        InferenceCode.RESPONSE,
                    )

                finished = _check_response(
                    chunk,
                    had_text=has_text,
                )

                if stopped and (chunk.content or finished):
                    raise InferenceError(
                        InferenceCode.RESPONSE,
                    )

                has_text = has_text or bool(chunk.content)
                stopped = stopped or finished

                yield chunk


def astream(
    prepared: PreparedRuntime,
    pool: httpx.AsyncBaseTransport,
    messages: Sequence[BaseMessage],
    *,
    authorize: Authorize,
) -> AsyncGenerator[AIMessageChunk]:
    """进入调用上下文时校验能力，首次消费时才授权并发出请求。"""
    validate(prepared, streaming=True)

    return _stream(prepared, pool, messages, authorize)


@contextmanager
def model_warning_policy() -> Generator[None]:
    """在独立进程的事件循环外安装模型响应警告策略。"""
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "error",
            # SDK 序列化任意异常字段时都可能带出原始值，不能只过滤正文。
            message=r"(?s)^Pydantic serializer warnings:.*PydanticSerializationUnexpectedValue",
            category=UserWarning,
            module=r"^pydantic\.main$",
        )
        yield
