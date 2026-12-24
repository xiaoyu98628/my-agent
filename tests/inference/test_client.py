"""使用真实的 LangChain、SDK、临时数据库和内存传输验证模型调用。"""

import asyncio
import json
import os
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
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
from app.inference.client import ModelClient
from app.inference.codes import InferenceCode
from app.inference.errors import InferenceError
from app.model_provider.capabilities import ModelCapabilities
from app.model_provider.codes import ModelCode
from app.model_provider.errors import ModelError
from app.model_provider.model_types import ModelInput
from app.model_provider.parameters import ModelParameters, ReasoningParameters
from app.model_provider.types import ProviderInput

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
async def test_no_retry_or_redirect(app: Application, status: int, code: InferenceCode) -> None:
    requests = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if not status:
            raise httpx.ReadTimeout("sensitive", request=request)
        return httpx.Response(
            status, headers={"Location": "https://elsewhere.test"}, json={"error": {"message": "sensitive"}}
        )

    client = ModelClient(app.models, httpx.MockTransport(handle))
    with pytest.raises(InferenceError) as exc:
        await client.ainvoke(await _model(app), [HumanMessage("hi")])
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
        model_id, expected_updated_at=model.updated_at, config=replace(model.config, remote_model_id="next")
    )
    await client.ainvoke(model_id, [HumanMessage("hi")])
    await app.models.update(
        model_id, expected_updated_at=changed.updated_at, config=replace(changed.config, enabled=False)
    )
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
        model.id, expected_updated_at=model.updated_at, config=replace(model.config, remote_model_id="gpt-5")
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
            credential.id, expected_updated_at=credential.updated_at, source=EnvReference(source)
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
    # 当前 LangChain 会丢弃 delta.refusal，无法判定拒答时至少应拒绝无正文的结果。
    if streaming:
        assert exc.value.error in (InferenceCode.REFUSED, InferenceCode.RESPONSE)
    else:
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


@pytest.mark.parametrize("action", ["break", "error", "cancel"])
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
