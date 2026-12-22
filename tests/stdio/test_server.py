"""验证 stdio 的消息处理、错误恢复和大小边界。"""

import json
from asyncio import CancelledError
from io import BytesIO
from unittest.mock import patch

import pytest

from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialConflictError
from app.stdio import server
from app.stdio.server import MessageTooLargeError, serve

_INFO = b'{"jsonrpc":"2.0","id":1,"method":"system.info"}\n'
_LIMIT = 1024 * 1024


def _exchange(data: bytes) -> bytes:
    reader = BytesIO(data)
    writer = BytesIO()
    serve(reader, writer, app_name="测试助手")
    assert not reader.closed and not writer.closed
    return writer.getvalue()


@pytest.mark.parametrize("request_id", ["a", 0, None])
def test_system_info(request_id: str | int | None) -> None:
    message = {"jsonrpc": "2.0", "id": request_id, "method": "system.info", "params": {}}
    output = _exchange((json.dumps(message) + "\n").encode())

    assert output.endswith(b"\n")
    assert json.loads(output) == {"jsonrpc": "2.0", "id": request_id, "result": {"name": "测试助手"}}


def test_no_response() -> None:
    assert _exchange(b"") == b""
    assert _exchange(b'\n  \n{"jsonrpc":"2.0","method":"system.info"}\n') == b""
    assert _exchange(b'{"jsonrpc":"2.0","method":"unknown"}\n') == b""
    assert _exchange(b'{"jsonrpc":"2.0","method":"system.info","params":{"x":1}}\n') == b""


@pytest.mark.parametrize("failure", [MemoryError, CancelledError, KeyboardInterrupt])
def test_dispatch_does_not_swallow_fatal_errors_or_cancellation(failure: type[BaseException]) -> None:
    writer = BytesIO()
    with patch.object(server, "_dispatch", side_effect=failure), pytest.raises(failure):
        serve(BytesIO(_INFO), writer, app_name="test")

    assert writer.getvalue() == b""


def test_credential_error_keeps_diagnostics_private(caplog: pytest.LogCaptureFixture) -> None:
    # 在凭据接口接入前，直接在分发边界模拟业务异常和底层原因。
    error = CredentialConflictError(
        CredentialCode.CONFLICT, detail="private-credential-marker", params={"note": "private-param-marker"}
    )
    error.__cause__ = ValueError("private-cause-marker")
    with patch.object(server, "_dispatch", side_effect=error):
        output = _exchange(_INFO)

    response = json.loads(output)
    assert response["id"] == 1
    assert "error" in response
    assert any(getattr(record, "error_type", None) == "CredentialConflictError" for record in caplog.records)
    for marker in ("private-credential-marker", "private-cause-marker", "private-param-marker"):
        assert marker not in str(response)
        assert marker not in caplog.text


@pytest.mark.parametrize(
    ("line", "code", "expected_id"),
    [
        (b"\xff", -32700, None),
        (b"bad-json", -32700, None),
        (b"NaN", -32700, None),
        (b"[]", -32600, None),
        (b'{"jsonrpc":"2.0","id":true,"method":"system.info"}', -32600, None),
        (b'{"jsonrpc":"2.0","id":2,"method":"unknown"}', -32601, 2),
        (b'{"jsonrpc":"2.0","id":3,"method":"system.info","params":{"x":1}}', -32602, 3),
    ],
)
def test_recovery(line: bytes, code: int, expected_id: int | None) -> None:
    first, second = _exchange(line + b"\n" + _INFO).splitlines()
    error = json.loads(first)

    assert error["jsonrpc"] == "2.0"
    assert error["id"] == expected_id
    assert error["error"]["code"] == code
    assert json.loads(second)["result"]["name"] == "测试助手"


def test_line_limit() -> None:
    line = _INFO.rjust(_LIMIT, b" ")
    assert json.loads(_exchange(line))["id"] == 1

    with pytest.raises(MessageTooLargeError):
        _exchange(b" " + line)


def test_flush_each_response() -> None:
    class Output(BytesIO):
        flush_count = 0

        def flush(self) -> None:
            super().flush()
            self.flush_count += 1

    writer = Output()
    serve(BytesIO(_INFO * 2), writer, app_name="test")
    assert writer.flush_count == 2
