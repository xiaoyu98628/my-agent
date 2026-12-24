"""按模型 ID 解析运行配置并执行异步文本对话。"""

from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from contextlib import asynccontextmanager
from uuid import UUID

import httpx
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage, SystemMessage

from app.inference import chat_completions
from app.inference.codes import InferenceCode
from app.inference.errors import InferenceError
from app.model_provider.model_service import ModelService
from app.model_provider.parameters import ModelParameters


def _text_messages(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    if not messages:
        raise InferenceError(InferenceCode.INVALID)

    result: list[BaseMessage] = []

    for message in messages:
        if type(message) not in (SystemMessage, HumanMessage, AIMessage):
            raise InferenceError(InferenceCode.UNSUPPORTED)

        if not isinstance(message.content, str):
            raise InferenceError(InferenceCode.UNSUPPORTED)

        # 普通回复可能带有空的 refusal 字段，允许直接作为下一轮历史。
        empty_refusal = isinstance(message, AIMessage) and message.additional_kwargs == {"refusal": None}

        if message.additional_kwargs and not empty_refusal:
            raise InferenceError(InferenceCode.UNSUPPORTED)

        if isinstance(message, AIMessage) and (message.tool_calls or message.invalid_tool_calls):
            raise InferenceError(InferenceCode.UNSUPPORTED)

        result.append(type(message)(content=message.content, name=message.name))

    return result


class ModelClient:
    """每次调用重新解析模型，连接池由应用持有。"""

    def __init__(self, models: ModelService, pool: httpx.AsyncBaseTransport) -> None:
        self._models = models
        self._pool = pool

    async def ainvoke(
        self,
        model_id: UUID,
        messages: Sequence[BaseMessage],
        *,
        overrides: ModelParameters | None = None,
    ) -> AIMessage:
        """等待完整回复，仅为字段齐全的用量提供汇总统计。"""
        texts = _text_messages(messages)
        prepared = await self._models.prepare(model_id, overrides=overrides)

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
    ) -> AsyncGenerator[AsyncIterator[AIMessageChunk]]:
        """自然读完表示成功，提前退出会关闭响应，不会补发请求。

        分片用量由 SDK 归一化，不能用于费用结算。
        """
        texts = _text_messages(messages)
        prepared = await self._models.prepare(model_id, overrides=overrides)

        chunks = chat_completions.astream(
            prepared,
            self._pool,
            texts,
            authorize=self._models.authorize,
        )

        try:
            yield chunks

        except BaseException as primary:
            # 清理失败不能替换消费方异常或取消信号。
            try:
                await chunks.aclose()
            except Exception as cleanup:
                primary.add_note(f"模型流关闭失败（{type(cleanup).__name__}）")

            raise

        else:
            try:
                await chunks.aclose()
            except httpx.HTTPError:
                raise InferenceError(InferenceCode.UNAVAILABLE) from None
