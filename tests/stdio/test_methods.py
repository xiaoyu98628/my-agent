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
from app.pagination import MAX_PAGE_OFFSET
from app.stdio.codes import RpcCode
from app.stdio.params import (
    Change,
    CredentialCreate,
    GroupCreate,
    GroupRename,
    InferenceParams,
    ModelConfig,
    Params,
    ProviderConfig,
    WorkspaceConfig,
    WorkspaceList,
)
from app.stdio.protocol import ControlMethod, Event, Method, Request, encode_response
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


def test_workspace_offset_boundaries() -> None:
    assert WorkspaceList().offset == 0
    assert WorkspaceList(offset=0).offset == 0
    assert WorkspaceList(offset=MAX_PAGE_OFFSET).offset == 2**63 - 1

    for invalid in (-1, 2**63, True, False, 1.0, "1", None):
        with pytest.raises(ValidationError) as caught:
            WorkspaceList.model_validate({"offset": invalid})
        assert caught.value.errors()[0]["loc"] == ("offset",)


@pytest.mark.parametrize(
    ("schema", "field", "other"),
    [
        (GroupCreate, "name", {}),
        (GroupRename, "name", {"id": str(uuid4()), "expected_revision": 1}),
        (WorkspaceConfig, "name", {}),
        (ProviderConfig, "name", {"base_url": "https://example.test/v1"}),
        (ModelConfig, "display_name", {"provider_id": str(uuid4()), "remote_model_id": "m" * 257, "enabled": True}),
    ],
    ids=["group-create", "group-rename", "workspace", "provider", "model"],
)
def test_display_name_limit_at_protocol_boundary(schema: type[Params], field: str, other: dict[str, object]) -> None:
    # 按 Unicode 码点计数。远端模型标识不属于本地显示名称。
    name = "🦊" * 256
    config = schema.model_validate({**other, field: name})
    assert config.model_dump(mode="json", exclude_unset=True) == {**other, field: name}
    with pytest.raises(ValidationError) as caught:
        schema.model_validate({**other, field: name + "字"})
    (error,) = caught.value.errors()
    assert error["loc"] == (field,)
    assert error["type"] == "string_too_long"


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
