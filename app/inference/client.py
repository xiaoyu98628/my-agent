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
from app.model_provider.model_types import ModelRuntimeConfig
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
        if message.additional_kwargs and message.additional_kwargs != {"refusal": None}:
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

    async def _resolve(
        self, model_id: UUID, overrides: ModelParameters | None, *, streaming: bool
    ) -> ModelRuntimeConfig:
        runtime = await self._models.resolve(model_id, overrides=overrides)

        if runtime.provider.config.protocol != "chat_completions":
            raise InferenceError(InferenceCode.UNSUPPORTED)

        caps = runtime.model.config.capabilities

        if caps is not None:
            if streaming and caps.streaming is False:
                raise InferenceError(InferenceCode.UNSUPPORTED)

            for modalities in (caps.input_modalities, caps.output_modalities):
                if modalities is not None and "text" not in modalities:
                    raise InferenceError(InferenceCode.UNSUPPORTED)

        return runtime

    async def ainvoke(
        self, model_id: UUID, messages: Sequence[BaseMessage], *, overrides: ModelParameters | None = None
    ) -> AIMessage:
        """等待完整回复，保留供应商实际返回的用量。"""
        texts = _text_messages(messages)
        runtime = await self._resolve(model_id, overrides, streaming=False)

        return await chat_completions.ainvoke(runtime, self._pool, texts)

    @asynccontextmanager
    async def stream(
        self, model_id: UUID, messages: Sequence[BaseMessage], *, overrides: ModelParameters | None = None
    ) -> AsyncGenerator[AsyncIterator[AIMessageChunk]]:
        """仅自然读完表示成功。提前退出上下文会关闭响应，不会补发请求。"""
        texts = _text_messages(messages)
        runtime = await self._resolve(model_id, overrides, streaming=True)

        chunks = chat_completions.astream(runtime, self._pool, texts)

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
