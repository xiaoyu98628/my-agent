"""用真实 stdio 路由、数据库、内存密钥库和模拟 HTTP 响应验证管理与模型调用。"""

import asyncio
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event as sql_event
from sqlalchemy.orm import Session

from app.bootstrap import build
from app.bootstrap.application import Application
from app.config.database import DatabaseSettings
from app.config.settings import Settings
from app.credentials.key_store import SystemKeyStore
from app.stdio import methods, protocol
from app.stdio.methods import build_methods
from app.stdio.router import Router
from app.stdio.server import serve
from app.stdio.transport import MAX_LINE_BYTES
from tests.credentials.memory_keyring import MemoryKeyring
from tests.stdio.duplex import Duplex, cancel_line, request_line

pytestmark = pytest.mark.asyncio

_BASE = {"id": "chatcmpl-test", "created": 1, "model": "chat-v1"}
_USAGE = {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}
_MESSAGES = [{"role": "user", "content": "你好"}]
_CONFIG = {"name": "示例", "base_url": "https://example.test/v1", "enabled": True}
_MODEL = {"remote_model_id": "chat-v1", "display_name": "模型", "enabled": True, "max_output_tokens": 128}


def _event(text: str = "", *, reason: str | None = None, usage: bool = False) -> bytes:
    delta = {"role": "assistant", "content": text} if text else {}
    choice = {"index": 0, "delta": delta, "finish_reason": reason}
    data = {**_BASE, "object": "chat.completion.chunk", "choices": [] if usage else [choice]}
    if usage:
        data["usage"] = _USAGE
    return f"data: {json.dumps(data)}\n\n".encode()


class _Pool(httpx.MockTransport):
    def __init__(self) -> None:
        super().__init__(self._reply)
        self.requests: list[httpx.Request] = []
        self.close_count = 0
        self.waiting = asyncio.Event()
        self.closed = asyncio.Event()
        self.events: tuple[bytes, ...] | None = None

    async def aclose(self) -> None:
        self.close_count += 1
        await super().aclose()

    def _reply(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content)
        if not body["stream"]:
            choice = {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "你好"}}
            return httpx.Response(
                200, json={**_BASE, "object": "chat.completion", "choices": [choice], "usage": _USAGE}
            )

        mode = body["messages"][-1]["content"]
        pool = self

        class Body(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                if pool.events is not None:
                    for event in pool.events:
                        yield event
                    yield b"data: [DONE]\n\n"
                    return
                yield _event("你")
                if mode == "wait":
                    pool.waiting.set()
                    await asyncio.Event().wait()
                if mode == "disconnect":
                    raise httpx.ReadError("private-upstream")
                yield _event("好")
                yield _event(reason="length" if mode == "length" else "stop")
                yield _event(usage=True)
                yield b"data: [DONE]\n\n"

            async def aclose(self) -> None:
                pool.closed.set()

        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Body())


@pytest.fixture
def pool() -> _Pool:
    return _Pool()


@pytest_asyncio.fixture
async def application(
    tmp_path: Path, startup_settings: DatabaseSettings, monkeypatch: pytest.MonkeyPatch, pool: _Pool
) -> AsyncIterator[Application]:
    for name in tuple(os.environ):
        if name.startswith(("OPENAI_", "LANGCHAIN_", "LANGSMITH_")):
            monkeypatch.delenv(name)
    backend = MemoryKeyring()
    monkeypatch.setattr(
        build, "SystemKeyStore", lambda data_dir: SystemKeyStore(data_dir, backend_factory=lambda: backend)
    )
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *, trust_env: pool)
    settings = Settings(config_file=tmp_path / "config.toml", database=startup_settings)
    async with build.open_application(settings, environment={"TEST_TOKEN": "test-only"}) as app:
        yield app
        assert pool.close_count == 0
    assert pool.close_count == 1


class _Rpc(Duplex):
    async def call(self, method: str, **params: object) -> dict[str, object]:
        await self.input.put(request_line(0, method, **params))
        reply = await asyncio.wait_for(self.receive(), timeout=10)
        assert reply["id"] == 0 and reply["jsonrpc"] == "2.0"
        return reply

    async def result(self, method: str, **params: object) -> dict[str, object]:
        reply = await self.call(method, **params)
        assert "error" not in reply
        result = reply["result"]
        assert isinstance(result, dict)
        return result

    async def model(self) -> str:
        credential = await self.result("credential.create", source={"type": "env", "env_name": "TEST_TOKEN"})
        provider = await self.result("provider.create", config={**_CONFIG, "credential_id": credential["id"]})
        model = await self.result(
            "model.create",
            config={
                **_MODEL,
                "provider_id": provider["id"],
                "default_parameters": {"version": 1, "temperature": 0.7},
            },
        )
        mid = model["id"]
        assert isinstance(mid, str)
        return mid


@pytest_asyncio.fixture
async def rpc(application: Application) -> AsyncIterator[_Rpc]:
    handlers = build_methods(
        workspaces=application.workspaces,
        credentials=application.credentials,
        providers=application.providers,
        models=application.models,
        inference=application.inference,
    )
    router = Router(app_name=application.name, handlers=handlers)
    transport = _Rpc()
    task = asyncio.create_task(serve(transport, handler=router.dispatch))
    try:
        yield transport
    finally:
        await transport.input.put(b"")
        await asyncio.wait_for(task, timeout=10)
        assert transport.output.empty()


async def test_group_create_keeps_result_when_cancel_arrives_after_commit(rpc: _Rpc, application: Application) -> None:
    """数据库已经确认提交时，归还连接期间到达的取消不能抹掉创建回执。"""
    committed = asyncio.Event()

    def after_commit(_session: Session) -> None:
        committed.set()
        rpc.input.put_nowait(cancel_line(41))

    # 只控制取消通知的到达时机，使用真实的调度器、事务提交和连接归还。
    sql_event.listen(Session, "after_commit", after_commit)
    try:
        async with asyncio.timeout(10):
            await rpc.input.put(request_line(41, "workspace.group.create", name="提交后取消"))
            response = await rpc.receive()
    finally:
        sql_event.remove(Session, "after_commit", after_commit)

    assert committed.is_set()
    (group,) = await application.workspaces.list_groups(limit=2)
    assert group.name == "提交后取消"
    assert response["id"] == 41 and "result" in response, response
    result = response["result"]
    assert isinstance(result, dict) and result["id"] == str(group.id) and result["revision"] == group.revision


async def test_group_create_does_not_commit_an_unreportable_result(rpc: _Rpc, application: Application) -> None:
    """即使未超出输入字节限制，超长名称也必须在写入前被拒绝。"""
    name = "组" * 180_000
    request = {"jsonrpc": "2.0", "id": 1, "method": "workspace.group.create", "params": {"name": name}}
    line = (json.dumps(request, ensure_ascii=False) + "\n").encode()
    assert len(line) <= MAX_LINE_BYTES
    await rpc.input.put(line)
    async with asyncio.timeout(10):
        response = await rpc.receive()
        page = await rpc.call("workspace.group.list", limit=1)
        groups = await application.workspaces.list_groups(limit=1)

    assert response == {"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "Invalid params"}}
    assert not groups
    assert page["result"] == {"items": []}


async def test_model_create_rejects_unreportable_config_before_writing(rpc: _Rpc, application: Application) -> None:
    """使用不受显示名称限制的字段验证响应转义预算仍然在写入前生效。"""
    provider = await rpc.result("provider.create", config={**_CONFIG, "auth_type": "none"})
    config = {**_MODEL, "provider_id": provider["id"], "remote_model_id": "模" * 180_000}
    request = {"jsonrpc": "2.0", "id": 1, "method": "model.create", "params": {"config": config}}
    line = (json.dumps(request, ensure_ascii=False) + "\n").encode()
    assert len(line) <= MAX_LINE_BYTES
    assert len(json.dumps(config, ensure_ascii=True)) > protocol.MAX_OUTPUT_BYTES

    with patch.object(application.models, "create", wraps=application.models.create) as create:
        await rpc.input.put(line)
        response = await asyncio.wait_for(rpc.receive(), timeout=10)
        create.assert_not_called()
    assert response == {"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "Invalid params"}}
    assert await rpc.result("model.list") == {"items": [], "next_after_id": None}


async def test_group_list_can_retry_with_smaller_pages_after_output_limit(
    rpc: _Rpc, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await rpc.result("workspace.group.create", name="分组一")
    second = await rpc.result("workspace.group.create", name="分组二")

    # 每条记录单独能返回，合并后超出一行的字节预算。拒绝整页，允许客户端缩小分页重试。
    page = protocol.encode_response(0, {"items": [first, second]})
    monkeypatch.setattr(protocol, "MAX_OUTPUT_BYTES", len(page) - 1)
    reply = await rpc.call("workspace.group.list")
    assert reply == {"jsonrpc": "2.0", "id": 0, "error": {"code": -32005, "message": "Output limit exceeded"}}
    assert await rpc.result("workspace.group.list", limit=1) == {"items": [first]}
    assert await rpc.result("workspace.group.list", limit=1, after_id=first["id"]) == {"items": [second]}


async def test_workspace_list_retries_from_same_offset_after_output_limit(
    rpc: _Rpc, monkeypatch: pytest.MonkeyPatch
) -> None:
    """缩小分页重试时保留原偏移量，下一页从成功响应的 next_offset 继续。"""
    await rpc.result("workspace.create", config={"name": "已读"})
    second = await rpc.result("workspace.create", config={"name": "项目二"})
    third = await rpc.result("workspace.create", config={"name": "项目三"})
    page = protocol.encode_response(0, {"items": [second, third], "next_offset": None})
    monkeypatch.setattr(protocol, "MAX_OUTPUT_BYTES", len(page) - 1)

    reply = await rpc.call("workspace.list", offset=1, limit=2)
    assert reply["error"] == {"code": -32005, "message": "Output limit exceeded"}
    retry = await rpc.result("workspace.list", offset=1, limit=1)
    assert retry == {"items": [second], "next_offset": 2}
    last = await rpc.result("workspace.list", offset=retry["next_offset"], limit=1)
    assert last == {"items": [third], "next_offset": None}


async def test_group_and_workspace_revision(rpc: _Rpc) -> None:
    group = await rpc.result("workspace.group.create", name="分组")
    uid = group["id"]
    assert await rpc.result("workspace.group.list", limit=1) == {"items": [group]}
    assert await rpc.result("workspace.group.list", after_id=uid) == {"items": []}
    renamed = await rpc.result("workspace.group.rename", id=uid, expected_revision=1, name="工作")
    assert renamed["revision"] == 2
    config = {"name": "项目", "group_id": uid}
    saved = await rpc.result("workspace.create", config=config)
    wid = saved["id"]
    assert await rpc.result("workspace.get", id=wid) == saved
    assert await rpc.result("workspace.list", group_id=uid) == {"items": [saved], "next_offset": None}
    updated = await rpc.result("workspace.update", id=wid, expected_revision=1, config={**config, "name": "改名"})
    assert updated["revision"] == 2
    stale = await rpc.call("workspace.change_state", id=wid, expected_revision=1, action="pin")
    error = stale["error"]
    assert isinstance(error, dict) and error["data"]["code"] == "workspace.conflict"
    deleted = await rpc.result("workspace.change_state", id=wid, expected_revision=2, action="delete")
    assert deleted["deleted_at"] is not None
    assert await rpc.result("workspace.list", view="deleted") == {"items": [deleted], "next_offset": None}
    assert await rpc.result("workspace.group.delete", id=uid, expected_revision=2) == {}
    current = await rpc.result("workspace.get", id=wid)
    assert current["revision"] == 4
    current_config = current["config"]
    assert isinstance(current_config, dict) and current_config["group_id"] is None


async def test_encrypted_credential_and_provider_lifecycle(rpc: _Rpc, caplog: pytest.LogCaptureFixture) -> None:
    secret = "private-token"
    saved = await rpc.result("credential.create", source={"type": "encrypted", "secret": secret})
    cid = saved["id"]
    assert saved == await rpc.result("credential.get", id=cid)
    assert set(saved) == {"id", "kind", "source", "env_name", "created_at", "updated_at", "revision"}
    assert secret not in str(saved) + caplog.text
    changed = await rpc.result(
        "credential.replace_source", id=cid, expected_revision=1, source={"type": "env", "env_name": "TEST_TOKEN"}
    )
    assert changed["revision"] == 2 and changed["source"] == "env"
    config = {**_CONFIG, "credential_id": cid}
    provider = await rpc.result("provider.create", config=config)
    pid = provider["id"]
    assert await rpc.result("provider.get", id=pid) == provider
    assert await rpc.result("provider.list") == {"items": [provider], "next_after_id": None}
    failed = await rpc.call("credential.delete", id=cid, expected_revision=2)
    error = failed["error"]
    assert isinstance(error, dict) and error["data"]["code"] == "credential.in_use"
    changed = await rpc.result("provider.update", id=pid, expected_revision=1, config={**config, "name": "新名称"})
    assert changed["revision"] == 2
    assert await rpc.result("provider.delete", id=pid, expected_revision=2) == {}
    assert await rpc.result("credential.delete", id=cid, expected_revision=2) == {}


async def test_model_config_roundtrip_and_filtering(rpc: _Rpc) -> None:
    provider = await rpc.result("provider.create", config={**_CONFIG, "auth_type": "none"})
    defaults = {"version": 1, "temperature": 0, "top_p": None, "stop": []}
    config = {**_MODEL, "provider_id": provider["id"], "default_parameters": defaults}
    model = await rpc.result("model.create", config=config)
    mid = model["id"]
    assert await rpc.result("model.get", id=mid) == model
    stored = model["config"]
    assert isinstance(stored, dict) and stored["default_parameters"] == defaults
    updated = await rpc.result("model.update", id=mid, expected_revision=1, config={**config, "display_name": "新名称"})
    assert updated["revision"] == 2
    disabled = await rpc.result("model.set_enabled", id=mid, expected_revision=2, enabled=False)
    assert await rpc.result("model.list", selectable_only=True) == {"items": [], "next_after_id": None}
    assert await rpc.result("model.list", provider_id=provider["id"]) == {"items": [disabled], "next_after_id": None}
    assert await rpc.result("model.delete", id=mid, expected_revision=3) == {}


async def test_validation_and_notifications_do_not_execute(rpc: _Rpc, application: Application, pool: _Pool) -> None:
    with patch.object(application.credentials, "create", wraps=application.credentials.create) as create:
        await rpc.input.put(
            b'{"jsonrpc":"2.0","method":"credential.create","params":{"source":{"type":"env","env_name":"X"}}}\n'
        )
        assert await rpc.result("system.info") == {"name": application.name}
        create.assert_not_called()
    mid = await rpc.model()
    with patch.object(application.models, "prepare", wraps=application.models.prepare) as prepare:
        for method in ("inference.invoke", "inference.stream"):
            message = {"jsonrpc": "2.0", "method": method, "params": {"model_id": mid, "messages": _MESSAGES}}
            await rpc.input.put((json.dumps(message) + "\n").encode())
        assert await rpc.result("system.info") == {"name": application.name}
        prepare.assert_not_called()
    for invalid in ({"limit": True}, {"limit": 201}, {"limit": 0}, {"limit": "1"}, {"unknown": "private-marker"}):
        reply = await rpc.call("provider.list", **invalid)
        assert reply["error"] == {"code": -32602, "message": "Invalid params"}
    assert (await rpc.call("credential.resolve"))["error"] == {"code": -32601, "message": "Method not found"}
    assert not pool.requests


async def test_actual_call_uses_its_own_diagnostics(rpc: _Rpc, application: Application, pool: _Pool) -> None:
    mid = await rpc.model()
    unknown = [{"field": "temperature", "code": "unknown"}]
    with patch.object(application.credentials, "resolve", wraps=application.credentials.resolve) as read:
        assert await rpc.result("model.check", model_id=mid, streaming=True) == {"unconfirmed": unknown}
        adapter = await rpc.call("model.check", model_id=mid, overrides={"version": 1, "top_k": 5})
        error = adapter["error"]
        assert isinstance(error, dict) and error["data"]["code"] == "inference.unsupported"
        for method in ("model.check", "inference.invoke", "inference.stream"):
            args = {} if method == "model.check" else {"messages": _MESSAGES}
            failed = await rpc.call(method, model_id=mid, overrides={"version": 1, "max_tokens": 129}, **args)
            error = failed["error"]
            assert isinstance(error, dict) and error["code"] == -32602
            assert error["data"]["code"] == "model.parameters"
            assert error["data"]["issues"] == [{"field": "max_tokens", "code": "above_max", "limit": 128}]
        read.assert_not_called()
        assert not pool.requests
        with patch.object(application.models, "prepare", wraps=application.models.prepare) as prepare:
            result = await rpc.result(
                "inference.invoke", model_id=mid, messages=_MESSAGES, overrides={"version": 1, "temperature": None}
            )
            prepare.assert_awaited_once()
        read.assert_awaited_once()
    assert result == {
        "message": {"role": "assistant", "content": "你好"},
        "unconfirmed": [],
        "usage": {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3},
    }
    (request,) = pool.requests
    assert str(request.url) == "https://example.test/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer test-only"
    assert "temperature" not in json.loads(request.content)
    assert b"test-only" not in request.content


async def test_stream_usage_tail_and_diagnostics(rpc: _Rpc, pool: _Pool) -> None:
    mid = await rpc.model()
    await rpc.input.put(request_line("s", "inference.stream", model_id=mid, messages=_MESSAGES))
    async with asyncio.timeout(10):
        frames = [await rpc.receive() for _ in range(4)]
    usage = {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3}
    for seq, (text, tokens) in enumerate([("你", None), ("好", None), ("", usage)]):
        assert frames[seq] == {
            "jsonrpc": "2.0",
            "method": "inference.delta",
            "params": {"request_id": "s", "sequence": seq, "text": text, "usage": tokens},
        }
    assert frames[-1] == {
        "jsonrpc": "2.0",
        "id": "s",
        "result": {"event_count": 3, "unconfirmed": [{"field": "temperature", "code": "unknown"}]},
    }
    assert pool.closed.is_set()
    assert len(pool.requests) == 1
    assert "test-only" not in str(frames)


@pytest.mark.parametrize("extra", [0, 1])
async def test_unicode_split_preserves_text_and_emits_usage_once(rpc: _Rpc, pool: _Pool, extra: int) -> None:
    mid = await rpc.model()
    text = "😀" * (64 * 1024) + "好" * extra
    # 供应商将正文和用量放在同一条 SSE 消息里。
    event = json.loads(_event(text, reason="stop").removeprefix(b"data: "))
    pool.events = (f"data: {json.dumps({**event, 'usage': _USAGE})}\n\n".encode(),)
    await rpc.input.put(request_line("s", "inference.stream", model_id=mid, messages=_MESSAGES))
    async with asyncio.timeout(10):
        lines = [await rpc.output.get() for _ in range(1 + extra)]
        final = await rpc.receive()
    assert all(len(line) <= protocol.MAX_OUTPUT_BYTES for line in lines)
    usage = {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3}
    for seq, line in enumerate(lines):
        assert json.loads(line) == {
            "jsonrpc": "2.0",
            "method": "inference.delta",
            "params": {
                "request_id": "s",
                "sequence": seq,
                "text": text[:65536] if seq == 0 else "好",
                "usage": usage if seq == extra else None,
            },
        }
    assert final["id"] == "s"
    result = final["result"]
    assert isinstance(result, dict) and result["event_count"] == len(lines)
    assert pool.closed.is_set() and len(pool.requests) == 1


@pytest.mark.parametrize("short_by", [0, 1])
async def test_stream_budget_counts_encoded_frames_and_newlines(
    rpc: _Rpc, pool: _Pool, monkeypatch: pytest.MonkeyPatch, short_by: int
) -> None:
    assert methods._STREAM_BYTES == 8 * 1024 * 1024
    mid = await rpc.model()
    pool.events = (_event("你"), _event("好"), _event(reason="stop"))
    frames = [
        protocol.encode_notification("inference.delta", {"request_id": 0, "sequence": seq, "text": text, "usage": None})
        for seq, text in enumerate("你好")
    ]
    monkeypatch.setattr(methods, "_STREAM_BYTES", sum(map(len, frames)) - short_by)
    await rpc.input.put(request_line(0, "inference.stream", model_id=mid, messages=_MESSAGES))
    async with asyncio.timeout(10):
        for frame in frames[: 2 - short_by]:
            assert await rpc.output.get() == frame
        final = await rpc.receive()
    if short_by:
        assert final == {"jsonrpc": "2.0", "id": 0, "error": {"code": -32005, "message": "Output limit exceeded"}}
    else:
        assert final["id"] == 0 and isinstance(final["result"], dict)
        assert final["result"]["event_count"] == 2
    assert pool.closed.is_set() and len(pool.requests) == 1
    assert await rpc.result("system.info") == {"name": "my-agent"}


@pytest.mark.parametrize("limit", ["frame", "total"])
async def test_limit_before_first_delta_closes_response_and_keeps_connection(
    rpc: _Rpc, pool: _Pool, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    mid = await rpc.model()
    if limit == "frame":
        monkeypatch.setattr(protocol, "MAX_OUTPUT_BYTES", 256)
    else:
        monkeypatch.setattr(methods, "_STREAM_BYTES", 1)
    pool.events = (_event("x" * 300), _event(reason="stop"))
    reply = await rpc.call("inference.stream", model_id=mid, messages=_MESSAGES)
    assert reply == {"jsonrpc": "2.0", "id": 0, "error": {"code": -32005, "message": "Output limit exceeded"}}
    assert pool.closed.is_set() and len(pool.requests) == 1
    assert await rpc.result("system.info") == {"name": "my-agent"}


@pytest.mark.parametrize(
    ("mode", "code", "count"), [("length", "inference.incomplete", 2), ("disconnect", "inference.unavailable", 1)]
)
async def test_stream_error_after_text_is_terminal(
    rpc: _Rpc, pool: _Pool, mode: str, code: str, count: int, caplog: pytest.LogCaptureFixture
) -> None:
    mid = await rpc.model()
    await rpc.input.put(request_line(1, "inference.stream", model_id=mid, messages=[{"role": "user", "content": mode}]))
    async with asyncio.timeout(10):
        frames = [await rpc.receive() for _ in range(count)]
        final = await rpc.receive()
    assert all(frame["method"] == "inference.delta" for frame in frames)
    assert final["id"] == 1 and "result" not in final
    error = final["error"]
    assert isinstance(error, dict) and error["code"] == -32004 and error["data"]["code"] == code
    assert "private-upstream" not in str(final) + caplog.text
    assert pool.closed.is_set()
    assert len(pool.requests) == 1
    assert await rpc.result("system.info") == {"name": "my-agent"}


async def test_cancel_real_stream_releases_response_before_reusing_id(rpc: _Rpc, pool: _Pool) -> None:
    mid = await rpc.model()
    await rpc.input.put(
        request_line(0, "inference.stream", model_id=mid, messages=[{"role": "user", "content": "wait"}])
    )
    async with asyncio.timeout(10):
        first = await rpc.receive()
        assert first["params"] == {"request_id": 0, "sequence": 0, "text": "你", "usage": None}
        await pool.waiting.wait()
        # 另一个请求仍可使用同一供应商和共享连接池。
        await rpc.input.put(request_line("other", "inference.invoke", model_id=mid, messages=_MESSAGES))
        response = await rpc.receive()
        assert response["id"] == "other" and "result" in response
        assert not pool.closed.is_set()
        await rpc.input.put(cancel_line(0))
        assert await rpc.receive() == {
            "jsonrpc": "2.0",
            "id": 0,
            "error": {"code": -32002, "message": "Request cancelled"},
        }
        assert pool.closed.is_set()
        assert await rpc.result("system.info") == {"name": "my-agent"}
    assert len(pool.requests) == 2
