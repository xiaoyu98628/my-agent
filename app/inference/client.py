"""按模型 ID 解析运行配置并执行异步文本对话。"""

import asyncio
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Callable,
    Sequence,
)
from contextlib import asynccontextmanager
from uuid import UUID

import httpx
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    SystemMessage,
)

from app.inference import chat_completions
from app.inference.codes import InferenceCode
from app.inference.errors import InferenceError
from app.model_provider.compatibility import ParameterIssue
from app.model_provider.model_service import ModelService
from app.model_provider.model_types import PreparedRuntime
from app.model_provider.parameters import ModelParameters

type IssueHandler = Callable[[tuple[ParameterIssue, ...]], None]


def _text_messages(
    messages: Sequence[BaseMessage],
) -> list[BaseMessage]:
    if not messages:
        raise InferenceError(InferenceCode.INVALID)

    result: list[BaseMessage] = []

    for message in messages:
        if type(message) not in (
            SystemMessage,
            HumanMessage,
            AIMessage,
        ):
            raise InferenceError(InferenceCode.UNSUPPORTED)

        if not isinstance(message.content, str):
            raise InferenceError(InferenceCode.UNSUPPORTED)

        empty_refusal = isinstance(message, AIMessage) and message.additional_kwargs == {"refusal": None}

        if message.additional_kwargs and not empty_refusal:
            raise InferenceError(InferenceCode.UNSUPPORTED)

        if isinstance(message, AIMessage) and (message.tool_calls or message.invalid_tool_calls):
            raise InferenceError(InferenceCode.UNSUPPORTED)

        result.append(
            type(message)(
                content=message.content,
                name=message.name,
            )
        )

    return result


class ModelClient:
    """单次解析模型配置，连接池由应用持有。"""

    def __init__(
        self,
        models: ModelService,
        pool: httpx.AsyncBaseTransport,
    ) -> None:
        self._models = models
        self._pool = pool

    async def _prepare(
        self,
        model_id: UUID,
        *,
        overrides: ModelParameters | None,
        on_issues: IssueHandler | None,
    ) -> PreparedRuntime:
        prepared = await self._models.prepare(
            model_id,
            overrides=overrides,
        )

        if on_issues is not None:
            on_issues(prepared.issues)

        return prepared

    async def check(
        self,
        model_id: UUID,
        *,
        overrides: ModelParameters | None = None,
        streaming: bool = False,
    ) -> tuple[ParameterIssue, ...]:
        """检查模型声明和协议参数，不读取凭据或发起网络请求。

        不保证 SDK 构造、凭据解析和远端请求一定成功。
        """
        if type(streaming) is not bool:
            raise InferenceError(InferenceCode.INVALID)

        prepared = await self._prepare(
            model_id,
            overrides=overrides,
            on_issues=None,
        )

        chat_completions.validate(
            prepared,
            streaming=streaming,
        )

        return prepared.issues

    async def ainvoke(
        self,
        model_id: UUID,
        messages: Sequence[BaseMessage],
        *,
        overrides: ModelParameters | None = None,
        on_issues: IssueHandler | None = None,
    ) -> AIMessage:
        """执行完整文本调用，可同步接收本次参数兼容性诊断。"""
        texts = _text_messages(messages)

        prepared = await self._prepare(
            model_id,
            overrides=overrides,
            on_issues=on_issues,
        )

        return await chat_completions.ainvoke(
            prepared,
            self._pool,
            texts,
            authorize=self._models.authorize,
        )

    @asynccontextmanager
    async def stream(
        self,
        model_id: UUID,
        messages: Sequence[BaseMessage],
        *,
        overrides: ModelParameters | None = None,
        on_issues: IssueHandler | None = None,
    ) -> AsyncGenerator[AsyncIterator[AIMessageChunk]]:
        """执行流式文本调用，首次消费时授权并发出请求。

        自然读完表示成功，提前退出只关闭响应，不补发请求。
        分片用量由 SDK 归一化，不能直接用于费用结算。
        """
        texts = _text_messages(messages)

        prepared = await self._prepare(
            model_id,
            overrides=overrides,
            on_issues=on_issues,
        )

        chunks = chat_completions.astream(
            prepared,
            self._pool,
            texts,
            authorize=self._models.authorize,
        )

        primary: BaseException | None = None

        try:
            yield chunks

        except BaseException as exc:
            # 转发分片的生成器主动关闭时，仍需向调用方报告响应关闭失败。
            if not isinstance(exc, GeneratorExit):
                primary = exc

            raise

        finally:
            try:
                await chunks.aclose()

            except (Exception, asyncio.CancelledError) as cleanup:
                if primary is not None:
                    primary.add_note(f"模型流关闭失败（{type(cleanup).__name__}）")

                elif isinstance(cleanup, httpx.HTTPError):
                    raise InferenceError(InferenceCode.UNAVAILABLE) from None

                else:
                    raise
