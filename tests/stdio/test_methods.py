"""核对协议文档、注册方法、输入约束和错误响应的安全边界。"""

import json
import re
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialError
from app.stdio.codes import RpcCode
from app.stdio.methods import ControlMethod, Event, Method
from app.stdio.params import Change, CredentialCreate, InferenceParams
from app.stdio.protocol import Request, encode_response
from app.stdio.router import Router
from app.storage.codes import DatabaseCode
from app.storage.errors import DatabaseOperationError


def test_documented_protocol() -> None:
    document = (Path(__file__).resolve().parents[2] / "docs/stdio.md").read_text(encoding="utf-8")
    clients, events = document.split("## 客户端方法", 1)[1].split("## 服务端事件", 1)
    pattern = r"^\|\s*`([a-z0-9_.]+)`\s*\|"
    names = [item.value for item in (*Method, *ControlMethod, *Event)]
    assert len(names) == len(set(names))
    assert sorted(re.findall(pattern, clients, re.MULTILINE)) == sorted(m.value for m in (*Method, *ControlMethod))
    assert sorted(re.findall(pattern, events.split("## 数据约定")[0], re.MULTILINE)) == sorted(e.value for e in Event)
    assert set(re.findall(r"^- (-\d+) ", document, re.MULTILINE)) == {str(r.code) for r in RpcCode}


@pytest.mark.parametrize("revision", [0, -1, True, 1.0, "1", 2**63])
def test_reject_invalid_revision(revision: object) -> None:
    with pytest.raises(ValidationError):
        Change.model_validate({"id": str(uuid4()), "expected_revision": revision})


@pytest.mark.parametrize(
    "messages",
    [
        [],
        [{"role": "user", "content": "x"}] * 257,
        [{"role": "tool", "content": "x"}],
        [{"role": "assistant", "content": "ok", "tool_calls": []}],
        [{"role": "user", "content": ["text"]}],
    ],
)
def test_invalid_messages(messages: object) -> None:
    with pytest.raises(ValidationError):
        InferenceParams.model_validate({"model_id": str(uuid4()), "messages": messages})


def test_encrypted_source_rejects_extra_fields_and_hides_input() -> None:
    source = {"type": "encrypted", "secret": "private-marker"}
    assert "private-marker" not in repr(CredentialCreate.model_validate({"source": source}))
    with pytest.raises(ValidationError) as caught:
        CredentialCreate.model_validate({"source": {**source, "env_name": "private-marker"}})
    assert "private-marker" not in str(caught.value)


@pytest.mark.asyncio
async def test_route_only_returns_safe_business_errors() -> None:
    failure = CredentialError(CredentialCode.CONFLICT, detail="private-detail")
    failure.__cause__ = RuntimeError("private-cause")
    failure.add_note("private-note")
    request = Request(method="credential.get", params={}, request_id="x", notification=False)
    handler = AsyncMock(side_effect=failure)
    router = Router(app_name="test", handlers={Method.CREDENTIAL_GET: handler})
    reply = encode_response("x", await router.dispatch(request))
    assert b"private-" not in reply
    assert json.loads(reply)["error"] == {
        "code": -32004,
        "message": "Application error",
        "data": {"code": "credential.conflict", "kind": "conflict", "message": CredentialCode.CONFLICT.message},
    }
    for error in (
        DatabaseOperationError(DatabaseCode.OPERATION_FAILED),
        CredentialError(CredentialCode.DECRYPTION_FAILED),
    ):
        handler.side_effect = error
        with pytest.raises(type(error)) as caught:
            await router.dispatch(request)
        assert caught.value is error
