"""使用真实的 LangChain、SDK、临时数据库和内存传输验证模型调用。"""

import asyncio
import json
import os
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage, SystemMessage, ToolMessage

from app.bootstrap.application import Application
from app.bootstrap.build import open_application
from app.config.database import DatabaseSettings
from app.config.settings import Settings
from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialError
from app.credentials.types import EnvReference
from app.inference.chat_completions import model_warning_policy
from app.inference.chat_transport import ChatTransport
from app.inference.client import ModelClient
from app.inference.codes import InferenceCode
from app.inference.errors import InferenceError
from app.model_provider.capabilities import ModelCapabilities
from app.model_provider.codes import ModelCode
from app.model_provider.compatibility import ParameterIssue
from app.model_provider.errors import ModelError, ModelValidationError
from app.model_provider.model_types import ModelInput
from app.model_provider.parameters import ModelParameters, ReasoningParameters
from app.model_provider.provider_types import ProviderInput
from app.runtime import resources
from tests.log_events import WarningEvent

pytestmark = pytest.mark.asyncio
_USAGE = {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}
_BASE = {"id": "chatcmpl-test", "created": 1, "model": "chat-v1"}


@pytest.fixture(autouse=True)
def isolate_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    # SDK 和追踪配置都来自测试本身，避免读取开发机的真实令牌或连接到追踪服务。
    for name in tuple(os.environ):
        if name.startswith(("OPENAI_", "LANGCHAIN_", "LANGSMITH_")):
            monkeypatch.delenv(name)


@pytest_asyncio.fixture
async def app(tmp_path: Path, startup_settings: DatabaseSettings) -> AsyncIterator[Application]:
    path = tmp_path / "config.toml"
    path.write_text("", encoding="utf-8")
    settings = Settings(config_file=path, database=startup_settings)
    async with open_application(
        settings, environment={"TEST_TOKEN": "test-only", "NEXT_TOKEN": "test-next"}
    ) as instance:
        assert isinstance(instance.inference, ModelClient)
        yield instance


async def _model(
    app: Application,
    *,
    auth: bool = False,
    caps: ModelCapabilities | None = None,
    defaults: ModelParameters | None = None,
) -> UUID:
    credential = await app.credentials.create(kind="api_key", source=EnvReference("TEST_TOKEN")) if auth else None
    provider = await app.providers.create(
        ProviderInput(
            name="protected" if auth else "anonymous",
            base_url="https://example.test/v1/",
            auth_type="api_key" if auth else "none",
            credential_id=credential.id if credential else None,
            enabled=True,
        )
    )
    model = await app.models.create(
        ModelInput(
            provider_id=provider.id,
            remote_model_id="chat-v1",
            display_name="对话",
            enabled=True,
            capabilities=caps,
            default_parameters=defaults,
        )
    )
    return model.id


def _reply(reason: str | None = "stop", *, message: dict[str, object] | None = None) -> httpx.Response:
    if message is None:
        message = {"role": "assistant", "content": "好"}
    choice = {"index": 0, "message": message, "finish_reason": reason}
    return httpx.Response(200, json={**_BASE, "object": "chat.completion", "choices": [choice], "usage": _USAGE})


def _event(
    text: str = "", reason: str | None = None, *, usage: bool = False, delta: dict[str, object] | None = None
) -> bytes:
    if delta is None:
        delta = {"role": "assistant", "content": text} if text else {}
    choice = {"index": 0, "delta": delta, "finish_reason": reason}
    data = {**_BASE, "object": "chat.completion.chunk", "choices": [] if usage else [choice]}
    if usage:
        data["usage"] = _USAGE
    return f"data: {json.dumps(data)}\n\n".encode()


def _stream(*events: bytes) -> httpx.Response:
    return httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, content=b"".join(events) + b"data: [DONE]\n\n"
    )


async def test_request_and_usage(app: Application, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "ambient")
    monkeypatch.setenv("OPENAI_ORG_ID", "ambient")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "ambient")
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-Ambient: ambient")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://unexpected.test")
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _reply()

    client = ModelClient(app.models, httpx.MockTransport(handle))
    defaults = ModelParameters(version=1, temperature=0.5, top_p=0.8, max_tokens=123, stop=("end",))
    anonymous = await _model(app, defaults=defaults)
    protected = await _model(app, auth=True)
    messages = [SystemMessage("规则"), HumanMessage("你好")]
    overrides = ModelParameters(
        version=1,
        temperature=0,
        top_p=None,
        seed=0,
        presence_penalty=0,
        frequency_penalty=0,
        reasoning=ReasoningParameters(effort="low"),
    )
    first, second = await asyncio.gather(
        client.ainvoke(anonymous, messages, overrides=overrides), client.ainvoke(protected, messages)
    )
    assert isinstance(first, AIMessage) and first.content == second.content == "好"
    assert first.usage_metadata and first.usage_metadata["total_tokens"] == 3
    assert len(requests) == 2
    for req in requests:
        assert str(req.url) == "https://example.test/v1/chat/completions"
        assert req.method == "POST"
        assert not {"x-ambient", "openai-organization", "openai-project"}.intersection(req.headers)
        assert "ambient" not in str(dict(req.headers))
        assert b"test-only" not in req.content
        assert req.extensions["timeout"]["connect"] == 10
    anon = next(req for req in requests if "authorization" not in req.headers)
    assert any(req.headers.get("authorization") == "Bearer test-only" for req in requests)
    assert json.loads(anon.content) == {
        "model": "chat-v1",
        "messages": [{"role": "system", "content": "规则"}, {"role": "user", "content": "你好"}],
        "temperature": 0,
        "max_completion_tokens": 123,
        "stop": ["end"],
        "seed": 0,
        "presence_penalty": 0,
        "frequency_penalty": 0,
        "reasoning_effort": "low",
        "stream": False,
    }


async def test_stream_keeps_usage_after_stop(app: Application) -> None:
    requests = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return _stream(_event("好"), _event(reason="stop"), _event(usage=True))

    client = ModelClient(app.models, httpx.MockTransport(handle))
    async with client.stream(await _model(app), [HumanMessage("你好")]) as stream:
        chunks = [chunk async for chunk in stream]
    assert "".join(chunk.text for chunk in chunks) == "好"
    assert [chunk.usage_metadata["total_tokens"] for chunk in chunks if chunk.usage_metadata] == [3]
    assert requests[0]["stream"] is True
    assert requests[0]["stream_options"] == {"include_usage": True}


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        (None, InferenceCode.INCOMPLETE),
        ("length", InferenceCode.INCOMPLETE),
        ("content_filter", InferenceCode.REFUSED),
        ("tool_calls", InferenceCode.UNSUPPORTED),
        ("unknown", InferenceCode.RESPONSE),
    ],
)
@pytest.mark.parametrize("streaming", [False, True])
async def test_incomplete_or_invalid(
    app: Application, reason: str | None, code: InferenceCode, streaming: bool
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return _stream(_event("part"), _event(reason=reason)) if streaming else _reply(reason)

    client = ModelClient(app.models, httpx.MockTransport(handle))
    model_id = await _model(app)
    with pytest.raises(InferenceError) as exc:
        if streaming:
            async with client.stream(model_id, [HumanMessage("hi")]) as stream:
                _ = [part async for part in stream]
        else:
            await client.ainvoke(model_id, [HumanMessage("hi")])
    assert exc.value.error is code


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, InferenceCode.INVALID),
        (401, InferenceCode.AUTH),
        (403, InferenceCode.DENIED),
        (429, InferenceCode.LIMIT),
        (503, InferenceCode.UNAVAILABLE),
        (0, InferenceCode.TIMEOUT),
        (307, InferenceCode.UNAVAILABLE),
    ],
)
@pytest.mark.parametrize("streaming", [False, True])
async def test_no_retry_or_redirect(app: Application, status: int, code: InferenceCode, streaming: bool) -> None:
    requests = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if not status:
            raise httpx.ReadTimeout("sensitive", request=request)
        return httpx.Response(
            status, headers={"Location": "https://elsewhere.test"}, json={"error": {"message": "sensitive"}}
        )

    client = ModelClient(app.models, httpx.MockTransport(handle))
    model_id = await _model(app)
    with pytest.raises(InferenceError) as exc:
        if streaming:
            async with client.stream(model_id, [HumanMessage("hi")]) as chunks:
                await anext(chunks)
        else:
            await client.ainvoke(model_id, [HumanMessage("hi")])
    assert exc.value.error is code
    assert "sensitive" not in str(exc.value) and exc.value.__suppress_context__
    assert len(requests) == 1


async def test_local_contract(app: Application) -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("不支持的请求不应发送")

    client = ModelClient(app.models, httpx.MockTransport(unexpected))
    model_id = await _model(app, caps=ModelCapabilities(version=1, streaming=False))
    with pytest.raises(InferenceError, match="不支持"):
        async with client.stream(model_id, [HumanMessage("hi")]):
            pytest.fail("不支持流式")
    for params in (
        ModelParameters(version=1, top_k=0),
        ModelParameters(version=1, reasoning=ReasoningParameters(budget_tokens=3)),
    ):
        with pytest.raises(InferenceError, match="不支持"):
            await client.ainvoke(model_id, [HumanMessage("hi")], overrides=params)
    with pytest.raises(InferenceError, match="无效"):
        await client.ainvoke(model_id, [])
    with pytest.raises(InferenceError, match="不支持"):
        await client.ainvoke(model_id, [ToolMessage(content="text", tool_call_id="1")])


@pytest.mark.parametrize("action", ["break", "cancel", "error"])
async def test_stream_cleanup(app: Application, action: str) -> None:
    closed = asyncio.Event()
    waiting = asyncio.Event()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield _event("partial")
            waiting.set()
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            closed.set()

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Body())

    client = ModelClient(app.models, httpx.MockTransport(handle))
    model_id = await _model(app)

    async def consume() -> None:
        async with client.stream(model_id, [HumanMessage("test")]) as stream:
            async for chunk in stream:
                assert chunk.text == "partial"
                if action == "break":
                    break
                if action == "error":
                    raise ValueError("consumer")

    if action == "cancel":
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            task = group.create_task(consume())
            await waiting.wait()
            task.cancel()
        assert task.cancelled()
    elif action == "error":
        with pytest.raises(ValueError, match="consumer"):
            await consume()
    else:
        await consume()
    assert closed.is_set()


@pytest.mark.parametrize(
    "response", [{}, {"choices": []}, {"choices": [{"index": 0}]}, {"choices": None}, {"error": {"message": "private"}}]
)
async def test_invalid_response(app: Application, response: dict[str, object]) -> None:
    client = ModelClient(app.models, httpx.MockTransport(lambda req: httpx.Response(200, json=response)))
    with pytest.raises(InferenceError) as exc:
        await client.ainvoke(await _model(app), [HumanMessage("hi")])
    assert exc.value.error is InferenceCode.RESPONSE


async def test_next_call_reads_new_model_configuration(app: Application) -> None:
    seen = []

    async def handle(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["model"])
        return _reply()

    client = ModelClient(app.models, httpx.MockTransport(handle))
    model_id = await _model(app)
    model = await app.models.get(model_id)
    await client.ainvoke(model_id, [HumanMessage("hi")])
    changed = await app.models.update(
        model_id, expected_revision=model.revision, config=replace(model.config, remote_model_id="next")
    )
    await client.ainvoke(model_id, [HumanMessage("hi")])
    await app.models.update(model_id, expected_revision=changed.revision, config=replace(changed.config, enabled=False))
    with pytest.raises(ModelError) as exc:
        await client.ainvoke(model_id, [HumanMessage("hi")])
    assert exc.value.error is ModelCode.DISABLED
    assert seen == ["chat-v1", "next"]


async def test_application_borrows_one_pool(
    tmp_path: Path, startup_settings: DatabaseSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[httpx.Request] = []
    closed = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _reply()

    class Pool(httpx.MockTransport):
        async def aclose(self) -> None:
            closed.append(self)
            await super().aclose()

    pool = Pool(handle)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *, trust_env: pool)
    path = tmp_path / "config.toml"
    path.write_text("", encoding="utf-8")
    settings = Settings(config_file=path, database=startup_settings)
    async with open_application(settings, environment={"TEST_TOKEN": "invalid\r\nheader"}) as app:
        model_id = await _model(app, defaults=ModelParameters(version=1, stop=("end",)))
        answer = await app.inference.ainvoke(model_id, [HumanMessage("hi")])
        await app.inference.ainvoke(
            model_id, [HumanMessage("hi"), answer, HumanMessage("again")], overrides=ModelParameters(version=1, stop=())
        )
        with pytest.raises(InferenceError) as exc:
            await app.inference.ainvoke(await _model(app, auth=True), [HumanMessage("hi")])
        assert exc.value.error is InferenceCode.AUTH
        assert not closed
    assert len(requests) == 2
    assert closed == [pool]
    assert "stop" not in json.loads(requests[1].content)
    assert json.loads(requests[1].content)["messages"][1] == {"role": "assistant", "content": "好"}


async def test_stream_fails_after_partial_text(app: Application) -> None:
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield _event("part")
            raise httpx.ReadError("disconnected")

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Body())

    client = ModelClient(app.models, httpx.MockTransport(handle))
    async with client.stream(await _model(app), [HumanMessage("test")]) as stream:
        assert (await anext(stream)).text == "part"
        with pytest.raises(InferenceError) as exc:
            await anext(stream)
        assert exc.value.error is InferenceCode.UNAVAILABLE


async def test_no_silent_temperature_drop(app: Application) -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("禁止静默移除调用参数")

    client = ModelClient(app.models, httpx.MockTransport(unexpected))
    model = await app.models.get(await _model(app))
    await app.models.update(
        model.id, expected_revision=model.revision, config=replace(model.config, remote_model_id="gpt-5")
    )
    with pytest.raises(InferenceError) as exc:
        await client.ainvoke(model.id, [HumanMessage("hi")], overrides=ModelParameters(version=1, temperature=0))
    assert exc.value.error is InferenceCode.UNSUPPORTED


@pytest.mark.parametrize(
    "caps",
    [
        ModelCapabilities(version=1, input_modalities=("image",)),
        ModelCapabilities(version=1, output_modalities=("audio",)),
    ],
)
async def test_incompatible_modalities_are_rejected_before_http(app: Application, caps: ModelCapabilities) -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("已知不支持文本的模型不应发送请求")

    client = ModelClient(app.models, httpx.MockTransport(unexpected))
    with pytest.raises(InferenceError) as exc:
        await client.ainvoke(await _model(app, caps=caps), [HumanMessage("hi")])
    assert exc.value.error is InferenceCode.UNSUPPORTED


@pytest.mark.parametrize(
    "message",
    [
        HumanMessage(content=[{"type": "image_url", "image_url": {"url": "https://example.test/img"}}]),
        AIMessageChunk(content="partial"),
        AIMessage(content="", tool_calls=[{"name": "demo", "args": {}, "id": "1"}]),
        HumanMessage(content="hi", additional_kwargs={"custom": "private"}),
    ],
)
async def test_rejects_non_text_history(app: Application, message: BaseMessage) -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("不支持的消息不应发送")

    client = ModelClient(app.models, httpx.MockTransport(unexpected))
    with pytest.raises(InferenceError) as exc:
        await client.ainvoke(await _model(app), [message])
    assert exc.value.error is InferenceCode.UNSUPPORTED


async def test_rotated_credential_and_resolution_error(app: Application) -> None:
    auth = []

    def handle(request: httpx.Request) -> httpx.Response:
        auth.append(request.headers["authorization"])
        return _reply()

    client = ModelClient(app.models, httpx.MockTransport(handle))
    model_id = await _model(app, auth=True)
    model = await app.models.get(model_id)
    provider = await app.providers.get(model.config.provider_id)
    credential_id = provider.config.credential_id
    assert credential_id is not None
    credential = await app.credentials.get_info(credential_id)
    for source in ("NEXT_TOKEN", "MISSING_TOKEN"):
        await client.ainvoke(model_id, [HumanMessage("hi")])
        credential = await app.credentials.replace_source(
            credential.id, expected_revision=credential.revision, source=EnvReference(source)
        )
    with pytest.raises(CredentialError) as exc:
        await client.ainvoke(model_id, [HumanMessage("hi")])
    assert exc.value.error is CredentialCode.ENV_MISSING
    assert auth == ["Bearer test-only", "Bearer test-next"]


async def test_stream_snapshots_input_and_does_not_estimate_usage(app: Application) -> None:
    requests = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        # 允许正文和结束原因出现在同一分片。
        return _stream(_event("ok", reason="stop"))

    client = ModelClient(app.models, httpx.MockTransport(handle))
    messages = [HumanMessage("before")]
    async with client.stream(await _model(app), messages) as chunks:
        messages[0].content = "after"
        messages.clear()
        assert not requests
        reply = [part async for part in chunks]
    assert requests[0]["messages"] == [{"role": "user", "content": "before"}]
    assert "".join(part.text for part in reply) == "ok"
    assert all(part.usage_metadata is None for part in reply)


@pytest.mark.parametrize("streaming", [False, True])
async def test_explicit_refusal_is_not_a_successful_empty_reply(app: Application, streaming: bool) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        message = {"role": "assistant", "content": None, "refusal": "declined"}
        if streaming:
            return _stream(_event(delta=message), _event(reason="stop"))
        return _reply(message=message)

    client = ModelClient(app.models, httpx.MockTransport(handle))
    model_id = await _model(app)
    with pytest.raises(InferenceError) as exc:
        if streaming:
            async with client.stream(model_id, [HumanMessage("hi")]) as chunks:
                _ = [part async for part in chunks]
        else:
            await client.ainvoke(model_id, [HumanMessage("hi")])
    assert exc.value.error is InferenceCode.REFUSED


@pytest.mark.parametrize("streaming", [False, True])
async def test_legacy_function_call_cannot_hide_behind_stop(app: Application, streaming: bool) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        message = {"role": "assistant", "content": "hi", "function_call": {"name": "demo", "arguments": "{}"}}
        if streaming:
            return _stream(_event(delta=message), _event(reason="stop"))
        return _reply(message=message)

    client = ModelClient(app.models, httpx.MockTransport(handle))
    model_id = await _model(app)
    with pytest.raises(InferenceError) as exc:
        if streaming:
            async with client.stream(model_id, [HumanMessage("hi")]) as chunks:
                _ = [part async for part in chunks]
        else:
            await client.ainvoke(model_id, [HumanMessage("hi")])
    assert exc.value.error is InferenceCode.UNSUPPORTED


@pytest.mark.parametrize("extra", [_event("unexpected"), _event(reason="stop")], ids=["text", "duplicate-stop"])
async def test_stream_rejects_text_or_duplicate_finish_after_stop(app: Application, extra: bytes) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return _stream(_event("first"), _event(reason="stop"), extra)

    client = ModelClient(app.models, httpx.MockTransport(handle))
    seen = []
    async with client.stream(await _model(app), [HumanMessage("hi")]) as chunks:
        with pytest.raises(InferenceError) as exc:
            async for part in chunks:
                seen.append(part.text)
    assert exc.value.error is InferenceCode.RESPONSE
    assert "".join(seen) == "first"


@pytest.mark.parametrize("action", ["break", "error", "cancel", "generator-close"])
async def test_response_close_failure_preserves_consumer_outcome(app: Application, action: str) -> None:
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield _event("part")

        async def aclose(self) -> None:
            raise httpx.CloseError("private-close-error")

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Body())

    client = ModelClient(app.models, httpx.MockTransport(handle))
    model_id = await _model(app)

    async def messages() -> AsyncGenerator[AIMessageChunk]:
        async with client.stream(model_id, [HumanMessage("hi")]) as chunks:
            async for chunk in chunks:
                yield chunk

    if action == "generator-close":
        # 转发分片的调用方只取第一条就关闭外层生成器，仍需收到响应关闭失败的领域错误。
        source = messages()
        assert (await anext(source)).text == "part"
        with pytest.raises(InferenceError) as closed:
            await source.aclose()
        assert closed.value.error is InferenceCode.UNAVAILABLE
        assert "private-close-error" not in str(closed.value)
        return

    primary = asyncio.CancelledError() if action == "cancel" else ValueError("consumer")
    expected = InferenceError if action == "break" else type(primary)
    with pytest.raises(expected) as exc:
        async with client.stream(model_id, [HumanMessage("hi")]) as chunks:
            assert (await anext(chunks)).text == "part"
            if action != "break":
                raise primary
    if action == "break":
        assert isinstance(exc.value, InferenceError)
        assert exc.value.error is InferenceCode.UNAVAILABLE
    else:
        assert exc.value is primary
        assert any("CloseError" in note for note in primary.__notes__)
        assert "private-close-error" not in str(primary.__notes__)


@pytest.mark.parametrize(
    ("reason", "code"), [("length", InferenceCode.INCOMPLETE), ("content_filter", InferenceCode.REFUSED)]
)
async def test_response_close_failure_preserves_model_error(app: Application, reason: str, code: InferenceCode) -> None:
    # 错误发生在读取下一片时，消费方还未拿到结束分片。
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield _event("part")
            yield _event(reason=reason)

        async def aclose(self) -> None:
            raise httpx.CloseError("private-close-error")

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Body())

    client = ModelClient(app.models, httpx.MockTransport(handle))
    async with client.stream(await _model(app), [HumanMessage("hi")]) as chunks:
        assert (await anext(chunks)).text == "part"
        with pytest.raises(InferenceError) as exc:
            await anext(chunks)
    assert exc.value.error is code
    assert "private-close-error" not in str(exc.value)
    assert any("CloseError" in note for note in exc.value.__notes__)
    assert "private-close-error" not in str(exc.value.__notes__)


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("content", ["", None, " \n\t", "正常"])
async def test_text_contract(app: Application, streaming: bool, content: str | None) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        message = {"role": "assistant", "content": content}
        if streaming:
            return _stream(_event(delta=message), _event(reason="stop"), _event(usage=True))
        return _reply(message=message)

    client = ModelClient(app.models, httpx.MockTransport(handle))
    model_id = await _model(app)

    async def run() -> str:
        if streaming:
            async with client.stream(model_id, [HumanMessage("test")]) as chunks:
                return "".join([chunk.text async for chunk in chunks])

        return (await client.ainvoke(model_id, [HumanMessage("test")])).text

    if content:
        assert await run() == content
    else:
        with pytest.raises(InferenceError) as failed:
            await run()
        assert failed.value.error is InferenceCode.RESPONSE


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ((), InferenceCode.INCOMPLETE),
        ((_event(usage=True),), InferenceCode.INCOMPLETE),
        ((_event(reason="stop"),), InferenceCode.RESPONSE),
        ((b"data: {\n\n",), InferenceCode.RESPONSE),
    ],
    ids=["done-only", "usage-only", "empty-stop", "invalid-json"],
)
async def test_stream_without_text_distinguishes_missing_finish_from_bad_response(
    app: Application, events: tuple[bytes, ...], expected: InferenceCode
) -> None:
    client = ModelClient(app.models, httpx.MockTransport(lambda request: _stream(*events)))
    async with client.stream(await _model(app), [HumanMessage("test")]) as chunks:
        with pytest.raises(InferenceError) as failure:
            _ = [chunk async for chunk in chunks]
    assert failure.value.error is expected


async def test_refusal_after_partial_text_is_not_a_success(app: Application) -> None:
    response = _stream(_event("part"), _event(delta={"refusal": "declined"}), _event(reason="stop"))
    client = ModelClient(app.models, httpx.MockTransport(lambda request: response))

    async with client.stream(await _model(app), [HumanMessage("test")]) as chunks:
        assert (await anext(chunks)).text == "part"
        with pytest.raises(InferenceError) as failed:
            _ = [chunk async for chunk in chunks]

    assert failed.value.error is InferenceCode.REFUSED


@pytest.mark.parametrize("streaming", [False, True])
async def test_parameter_conflicts_reach_caller_before_authorization(app: Application, streaming: bool) -> None:
    model_id = await _model(app, auth=True, caps=ModelCapabilities(version=1, supports_stop=False))
    messages = [HumanMessage("你好")]
    # 模型未声明温度范围，只有明确不支持的停止序列属于冲突。
    overrides = ModelParameters(version=1, temperature=0, stop=("end",))

    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("参数冲突时不应发送请求")

    client = ModelClient(app.models, httpx.MockTransport(unexpected))
    with patch.object(app.credentials, "resolve", wraps=app.credentials.resolve) as read:
        with pytest.raises(ModelValidationError) as failed:
            if streaming:
                async with client.stream(model_id, messages, overrides=overrides):
                    pytest.fail("进入流上下文前应当拒绝参数冲突")
            else:
                await client.ainvoke(model_id, messages, overrides=overrides)

        assert failed.value.error is ModelCode.PARAMETERS
        assert failed.value.issues == (ParameterIssue("stop", "unsupported"),)
        read.assert_not_called()


@pytest.mark.parametrize("reason", ["streaming", "input", "output", "top_k", "budget", "temperature"])
async def test_unsupported_before_missing_credential(app: Application, reason: str) -> None:
    ref = await app.credentials.create(kind="api_key", source=EnvReference("MISSING_TOKEN"))
    provider = await app.providers.create(
        ProviderInput(name="需要认证", base_url="https://example.test/v1", credential_id=ref.id, enabled=True)
    )
    caps = ModelCapabilities(
        version=1,
        streaming=reason != "streaming",
        input_modalities=("image",) if reason == "input" else None,
        output_modalities=("audio",) if reason == "output" else None,
    )
    params = ModelParameters(
        version=1,
        top_k=0 if reason == "top_k" else None,
        reasoning=ReasoningParameters(budget_tokens=8) if reason == "budget" else None,
        temperature=0 if reason == "temperature" else None,
    )
    model = await app.models.create(
        ModelInput(
            provider_id=provider.id,
            remote_model_id="gpt-5" if reason == "temperature" else "chat-v1",
            display_name="测试",
            enabled=True,
            capabilities=caps,
            default_parameters=params,
        )
    )

    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("本地校验失败不应发出请求")

    client = ModelClient(app.models, httpx.MockTransport(unexpected))
    with patch.object(app.credentials, "resolve", wraps=app.credentials.resolve) as read:
        with pytest.raises(InferenceError) as failed:
            async with client.stream(model.id, [HumanMessage("test")]) as chunks:
                await anext(chunks)
        assert failed.value.error is InferenceCode.UNSUPPORTED
        if reason != "streaming":
            with pytest.raises(InferenceError) as failed:
                await client.ainvoke(model.id, [HumanMessage("test")])
            assert failed.value.error is InferenceCode.UNSUPPORTED
        read.assert_not_called()


async def test_unused_and_stale_stream_does_not_read_key(app: Application) -> None:
    model_id = await _model(app, auth=True)
    current = await app.models.get(model_id)

    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("未消费或已失效的流不能发出请求")

    client = ModelClient(app.models, httpx.MockTransport(unexpected))
    with patch.object(app.credentials, "resolve", wraps=app.credentials.resolve) as read:
        async with client.stream(model_id, [HumanMessage("test")]):
            pass
        async with client.stream(model_id, [HumanMessage("test")]) as chunks:
            await app.models.set_enabled(model_id, enabled=False, expected_revision=current.revision)
            with pytest.raises(ModelError) as failed:
                await anext(chunks)
        assert failed.value.error is ModelCode.CONFLICT
        read.assert_not_called()


@pytest.mark.parametrize("auth", [False, True])
async def test_transport_requires_this_requests_authorization(app: Application, auth: bool) -> None:
    model_id = await _model(app, auth=auth)
    prepared = await app.models.prepare(model_id)
    other = await app.models.prepare(model_id)
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _reply()

    async with ChatTransport(httpx.MockTransport(handle), prepared) as transport:
        with pytest.raises(InferenceError) as missing:
            await transport.handle_async_request(httpx.Request("POST", "https://example.test/v1/chat/completions"))
        with pytest.raises(InferenceError) as mixed:
            transport.bind(await app.models.authorize(other))
        assert missing.value.error is mixed.value.error is InferenceCode.AUTH

        transport.bind(await app.models.authorize(prepared))
        with pytest.raises(InferenceError) as invalid:
            await transport.handle_async_request(
                httpx.Request("POST", "https://other.example.test/v1/chat/completions")
            )
        assert invalid.value.error is InferenceCode.INVALID
    assert not seen


async def test_no_second_post_during_inflight_request(app: Application) -> None:
    prepared = await app.models.prepare(await _model(app, auth=True))
    runtime = await app.models.authorize(prepared)
    entered = asyncio.Event()
    resume = asyncio.Event()
    sent = 0

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        entered.set()
        await resume.wait()
        return _reply()

    endpoint = "https://example.test/v1/chat/completions"
    async with asyncio.timeout(5), ChatTransport(httpx.MockTransport(handle), prepared) as transport:
        transport.bind(runtime)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(transport.handle_async_request(httpx.Request("POST", endpoint)))
            try:
                await entered.wait()
                with pytest.raises(InferenceError) as failed:
                    await transport.handle_async_request(httpx.Request("POST", endpoint))
                assert failed.value.error is InferenceCode.INVALID
            finally:
                resume.set()
        assert sent == 1


@pytest.mark.parametrize("interrupted", [httpx.ReadTimeout, asyncio.CancelledError])
async def test_interrupted_post_still_consumes_send_attempt(app: Application, interrupted: type[BaseException]) -> None:
    prepared = await app.models.prepare(await _model(app, auth=True))
    runtime = await app.models.authorize(prepared)
    requests: list[httpx.Request] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise interrupted("请求中断")

    # 超时或取消后远端可能已经执行，重试必须由调用方明确发起一次新调用。
    endpoint = "https://example.test/v1/chat/completions"
    async with ChatTransport(httpx.MockTransport(handle), prepared) as transport:
        transport.bind(runtime)
        with pytest.raises(interrupted):
            await transport.handle_async_request(httpx.Request("POST", endpoint))
        with pytest.raises(InferenceError) as failed:
            await transport.handle_async_request(httpx.Request("POST", endpoint))
        assert failed.value.error is InferenceCode.INVALID
        assert len(requests) == 1


@pytest.mark.parametrize("streaming", [False, True])
async def test_block_response_is_not_plain_text(
    app: Application, streaming: bool, recwarn: pytest.WarningsRecorder
) -> None:
    message: dict[str, object] = {"role": "assistant", "content": [{"type": "text", "text": "private-block"}]}
    response = _stream(_event(delta=message, reason="stop")) if streaming else _reply(message=message)
    client = ModelClient(app.models, httpx.MockTransport(lambda request: response))
    model_id = await _model(app)
    with model_warning_policy(), pytest.raises(InferenceError) as failed:
        if streaming:
            async with client.stream(model_id, [HumanMessage("test")]) as chunks:
                _ = [part async for part in chunks]
        else:
            await client.ainvoke(model_id, [HumanMessage("test")])
    assert failed.value.error is InferenceCode.RESPONSE
    assert not any("private-block" in str(item.message) for item in recwarn)


@pytest.mark.parametrize("preflight", [True, False], ids=["check", "call"])
@pytest.mark.parametrize("streaming", [False, True])
async def test_http_rejected_before_credential_resolution(app: Application, streaming: bool, preflight: bool) -> None:
    model_id = await _model(app, auth=True)
    provider = await app.providers.get((await app.models.get(model_id)).config.provider_id)
    await app.providers.update(
        provider.id,
        config=replace(provider.config, base_url="http://example.test/v1"),
        expected_revision=provider.revision,
    )

    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("携带密钥的 HTTP 请求不得到达传输层")

    async with httpx.MockTransport(unexpected) as pool:
        client = ModelClient(app.models, pool)
        with patch.object(app.credentials, "resolve", wraps=app.credentials.resolve) as resolve:
            with pytest.raises(InferenceError) as caught:
                if preflight:
                    await client.check(model_id, streaming=streaming)
                elif streaming:
                    async with client.stream(model_id, [HumanMessage("test")]) as chunks:
                        _ = [part async for part in chunks]
                else:
                    await client.ainvoke(model_id, [HumanMessage("test")])
            assert caught.value.error is InferenceCode.INVALID
            resolve.assert_not_called()


async def test_http_anonymous_request_has_no_authorization_header(app: Application) -> None:
    model_id = await _model(app)
    provider = await app.providers.get((await app.models.get(model_id)).config.provider_id)
    await app.providers.update(
        provider.id,
        config=replace(provider.config, base_url="http://example.test/v1"),
        expected_revision=provider.revision,
    )

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.scheme == "http"
        assert "authorization" not in request.headers
        return _reply()

    client = ModelClient(app.models, httpx.MockTransport(respond))
    reply = await client.ainvoke(model_id, [HumanMessage("test")])
    assert reply.content == "好"


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("count", [-1, "private-usage-marker"], ids=["negative", "malformed"])
async def test_invalid_usage_is_rejected_without_logging_response(
    app: Application, streaming: bool, count: int | str, recwarn: pytest.WarningsRecorder
) -> None:
    usage = {**_USAGE, "prompt_tokens": count}
    if streaming:
        data = {**_BASE, "object": "chat.completion.chunk", "choices": [], "usage": usage}
        tail = f"data: {json.dumps(data)}\n\n".encode()
        response = _stream(_event("ok"), _event(reason="stop"), tail)
    else:
        response = httpx.Response(200, json={**_reply().json(), "usage": usage})

    client = ModelClient(app.models, httpx.MockTransport(lambda request: response))
    model_id = await _model(app)
    with model_warning_policy(), pytest.raises(InferenceError) as caught:
        if streaming:
            async with client.stream(model_id, [HumanMessage("test")]) as chunks:
                _ = [part async for part in chunks]
        else:
            await client.ainvoke(model_id, [HumanMessage("test")])
    assert caught.value.error is InferenceCode.RESPONSE
    assert not any("private-usage-marker" in str(item.message) for item in recwarn)


@pytest.mark.parametrize("missing", list(_USAGE))
async def test_missing_usage_field_does_not_invent_counts(app: Application, missing: str) -> None:
    usage = {key: count for key, count in _USAGE.items() if key != missing}
    response = httpx.Response(200, json={**_reply().json(), "usage": usage})
    client = ModelClient(app.models, httpx.MockTransport(lambda request: response))
    reply = await client.ainvoke(await _model(app), [HumanMessage("test")])
    assert reply.content == "好"
    assert reply.usage_metadata is None
    assert all(reply.response_metadata["token_usage"][key] == count for key, count in usage.items())


@pytest.mark.parametrize("exit_mode", ["stop", "break"])
async def test_cancellation_during_response_close_waits_for_release(
    app: Application, exit_mode: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """取消命中已经开始的响应关闭时，必须等底层流释放完毕再退出。"""
    closing = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    closed_at_exit: list[bool] = []
    attempts = 0
    warning = WarningEvent("runtime.cleanup_slow.http_response")
    monkeypatch.setattr(resources, "DEFAULT_CLEANUP_WARNING_SECONDS", 0)

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield _event("part")
            yield _event(reason="stop")
            yield b"data: [DONE]\n\n"

        async def aclose(self) -> None:
            nonlocal attempts
            attempts += 1
            closing.set()
            await release.wait()
            closed.set()

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Body())

    model_id = await _model(app)
    async with httpx.MockTransport(handle) as pool:
        client = ModelClient(app.models, pool)

        async def consume() -> None:
            try:
                async with client.stream(model_id, [HumanMessage("test")]) as chunks:
                    async for chunk in chunks:
                        if exit_mode == "break" and chunk.content:
                            break
            finally:
                # 即便后台任务稍后释放成功，也不能在响应关闭前交还请求所有权。
                closed_at_exit.append(closed.is_set())

        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            task = group.create_task(consume())
            try:
                with caplog.filtering(warning):
                    await closing.wait()
                    task.cancel()
                    await warning.received.wait()
                    # 让取消先到达正在等待的协程，再允许底层释放资源。
                    await asyncio.sleep(0)
                    assert not task.done() and not closed.is_set()
            finally:
                release.set()
        assert task.cancelled()
        assert attempts == 1
        assert closed.is_set(), "请求已退出，但底层响应的 aclose 被中断"
        assert closed_at_exit == [True]
        assert caplog.messages.count(warning.message) == 1


@pytest.mark.parametrize("source", ["consumer", "model"])
async def test_late_cancel_during_close_preserves_existing_failure(app: Application, source: str) -> None:
    """清理开始前已经产生的异常，不能被清理期间迟到的取消覆盖。"""
    closing = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    primary = ValueError("consumer")

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield _event("part")
            yield _event(reason="length")

        async def aclose(self) -> None:
            closing.set()
            await release.wait()
            closed.set()

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Body())

    model_id = await _model(app)
    async with httpx.MockTransport(handle) as pool:
        client = ModelClient(app.models, pool)

        async def consume() -> None:
            async with client.stream(model_id, [HumanMessage("test")]) as chunks:
                assert (await anext(chunks)).text == "part"
                if source == "consumer":
                    raise primary
                await anext(chunks)

        async with asyncio.timeout(5):
            task = asyncio.create_task(consume())
            try:
                await closing.wait()
                task.cancel("late")
                await asyncio.sleep(0)
            finally:
                release.set()
                (outcome,) = await asyncio.gather(task, return_exceptions=True)

    assert closed.is_set()
    if source == "consumer":
        assert outcome is primary
    else:
        assert isinstance(outcome, InferenceError) and outcome.error is InferenceCode.INCOMPLETE


async def test_cancel_pending_read_preserves_cancellation_if_close_fails(app: Application) -> None:
    """取消命中 SDK 正在读取的分片时，清理异常不能替换取消原因。"""
    reading = asyncio.Event()
    closed = asyncio.Event()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield _event("part")
            reading.set()
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            closed.set()
            raise httpx.CloseError("private-close-marker")

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Body())

    model_id = await _model(app)
    async with httpx.MockTransport(handle) as pool:
        client = ModelClient(app.models, pool)

        async def consume() -> None:
            async with client.stream(model_id, [HumanMessage("test")]) as chunks:
                assert (await anext(chunks)).text == "part"
                await anext(chunks)

        async with asyncio.timeout(5):
            task = asyncio.create_task(consume())
            try:
                await reading.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            assert closed.is_set()
