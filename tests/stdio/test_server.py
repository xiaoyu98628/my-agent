"""验证 stdio 的消息处理、错误恢复和大小边界。"""

import asyncio
import json
from asyncio import CancelledError
from collections.abc import Buffer
from io import BytesIO
from unittest.mock import patch

import pytest

from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialError
from app.stdio.codes import RpcCode, StdioCode
from app.stdio.errors import MessageTooLargeError, StdioError
from app.stdio.router import Router
from app.stdio.server import serve
from app.stdio.transport import StreamTransport

_INFO = b'{"jsonrpc":"2.0","id":1,"method":"system.info"}\n'
_LIMIT = 1024 * 1024


def _run(reader: BytesIO, writer: BytesIO, *, app_name: str) -> None:
    router = Router(app_name=app_name, handlers={})
    asyncio.run(serve(StreamTransport(reader, writer), handler=router.dispatch))


def _exchange(data: bytes) -> bytes:
    reader = BytesIO(data)
    writer = BytesIO()
    _run(reader, writer, app_name="测试助手")
    assert not reader.closed and not writer.closed
    return writer.getvalue()


def test_rpc_codes_have_unique_numbers_and_fixed_public_messages() -> None:
    # 枚举成员是二元组，@unique 无法发现同一数字对应不同文案的情况。
    codes = [(member.code, member.message) for member in RpcCode.__members__.values()]
    assert len(codes) == len({number for number, _ in codes})
    assert dict(codes) == {
        -32700: "Parse error",
        -32600: "Invalid Request",
        -32601: "Method not found",
        -32602: "Invalid params",
        -32603: "Internal error",
        -32001: "Server busy",
        -32002: "Request cancelled",
        -32003: "Request timed out",
        -32004: "Application error",
        -32005: "Output limit exceeded",
    }


@pytest.mark.parametrize("request_id", ["a", "", 0, None])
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
    with patch.object(Router, "dispatch", side_effect=failure), pytest.raises(failure):
        _run(BytesIO(_INFO), writer, app_name="test")

    assert writer.getvalue() == b""


@pytest.mark.parametrize("code", [CredentialCode.CONFLICT, CredentialCode.NOT_FOUND])
def test_credential_error_keeps_diagnostics_private(code: CredentialCode, caplog: pytest.LogCaptureFixture) -> None:
    # 模拟绕过路由映射的异常，调度器只能返回固定内部错误。
    error = CredentialError(code, detail="private-credential-marker")
    error.add_note("private-note-marker")
    error.__cause__ = ValueError("private-cause-marker")
    with patch.object(Router, "dispatch", side_effect=error):
        output = _exchange(_INFO)

    response = json.loads(output)
    assert response["id"] == 1
    assert response["error"] == {"code": -32603, "message": "Internal error"}
    [record] = [item for item in caplog.records if item.getMessage() == "stdio.request_failed"]
    assert getattr(record, "error_type", None) == "CredentialError"
    assert getattr(record, "diagnostic", None) is code
    for marker in ("private-credential-marker", "private-cause-marker", "private-note-marker"):
        assert marker not in str(response)
        assert marker not in caplog.text


@pytest.mark.parametrize(
    ("line", "code", "expected_id"),
    [
        (b"\xff", -32700, None),
        (b"bad-json", -32700, None),
        (b"NaN", -32700, None),
        (b'{"jsonrpc":"2.0","method":"system.info","params":{"x":-Infinity}}', -32700, None),
        (b'{"jsonrpc":"2.0","method":"system.info","params":{"x":1e999}}', -32700, None),
        (b"[]", -32600, None),
        (b'{"jsonrpc":"2.0","id":2,"method":"system.info","method":"system.shutdown"}', -32600, None),
        (b'{"jsonrpc":"2.0","id":2,"id":3,"method":"system.info"}', -32600, None),
        (b'{"jsonrpc":"2.0","id":2,"method":"system.info","params":{"items":[{"x":1,"x":2}]}}', -32600, None),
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
    public = next(member for member in RpcCode if member.code == code)
    assert error["error"] == {"code": code, "message": public.message}
    assert "result" not in error
    assert json.loads(second)["result"]["name"] == "测试助手"


def test_line_limit() -> None:
    line = _INFO.rjust(_LIMIT, b" ")
    assert json.loads(_exchange(line))["id"] == 1

    reader = BytesIO(b" " + line + _INFO)
    writer = BytesIO()
    with pytest.raises(MessageTooLargeError) as failure:
        _run(reader, writer, app_name="test")
    assert isinstance(failure.value, ValueError)
    assert isinstance(failure.value, StdioError)
    assert failure.value.error is StdioCode.LINE_TOO_LARGE
    assert reader.tell() == _LIMIT + 1
    assert writer.getvalue() == b""


def test_flush_each_response() -> None:
    class Output(BytesIO):
        flush_count = 0

        def flush(self) -> None:
            super().flush()
            self.flush_count += 1

    writer = Output()
    _run(BytesIO(_INFO * 2), writer, app_name="test")
    assert writer.flush_count == 2


@pytest.mark.parametrize("value", [object(), float("nan"), float("inf"), float("-inf")])
def test_encoding_failure_isolated_before_first_write(value: object, caplog: pytest.LogCaptureFixture) -> None:
    request = b'{"jsonrpc":"2.0","id":0,"method":"system.info"}\n'
    with patch.object(Router, "dispatch", side_effect=[{"private-marker": value}, {"name": "ok"}]):
        output = _exchange(request + _INFO)
    error, reply = map(json.loads, output.splitlines())
    assert error == {"jsonrpc": "2.0", "id": 0, "error": {"code": -32603, "message": "Internal error"}}
    assert reply["result"] == {"name": "ok"}
    assert b"private-marker" not in output and "private-marker" not in caplog.text
    [record] = caplog.records
    assert getattr(record, "diagnostic", None) is StdioCode.ENCODE_FAILED


def test_notification_result_is_never_encoded(caplog: pytest.LogCaptureFixture) -> None:
    notice = b'{"jsonrpc":"2.0","method":"system.info"}\n'
    with patch.object(Router, "dispatch", side_effect=[{"unused": object()}, {"name": "ok"}]) as dispatch:
        output = _exchange(notice + _INFO)
    assert dispatch.call_count == 2
    assert json.loads(output) == {"jsonrpc": "2.0", "id": 1, "result": {"name": "ok"}}
    assert not caplog.records


def test_short_writes_are_completed() -> None:
    class Output(BytesIO):
        def write(self, data: Buffer, /) -> int:
            return super().write(memoryview(data)[:3])

    writer = Output()
    _run(BytesIO(_INFO * 2), writer, app_name="test")
    assert [json.loads(line)["result"]["name"] for line in writer.getvalue().splitlines()] == ["test", "test"]


@pytest.mark.parametrize("reported", [0, None, -1, _LIMIT + 1])
def test_invalid_write_count_stops_instead_of_restarting_response(reported: int | None) -> None:
    reader = BytesIO(_INFO * 2)
    writer = BytesIO()
    with patch.object(writer, "write", return_value=reported) as write, pytest.raises(StdioError) as caught:
        _run(reader, writer, app_name="test")
    assert caught.value.error is StdioCode.WRITE_FAILED
    write.assert_called_once()
    assert reader.read() == _INFO


@pytest.mark.parametrize(
    ("operation", "exception", "code"),
    [
        ("readline", OSError, StdioCode.READ_FAILED),
        ("readline", BrokenPipeError, StdioCode.READ_FAILED),
        ("readline", ValueError, StdioCode.READ_FAILED),
        ("write", OSError, StdioCode.WRITE_FAILED),
        ("write", ValueError, StdioCode.WRITE_FAILED),
        ("flush", OSError, StdioCode.WRITE_FAILED),
        ("flush", ValueError, StdioCode.WRITE_FAILED),
        ("write", BrokenPipeError, StdioCode.OUTPUT_CLOSED),
        ("flush", BrokenPipeError, StdioCode.OUTPUT_CLOSED),
    ],
)
def test_transport_failure_keeps_cause(operation: str, exception: type[OSError | ValueError], code: StdioCode) -> None:
    reader, writer = BytesIO(_INFO * 2), BytesIO()
    stream = reader if operation == "readline" else writer
    fault = exception("private-marker")
    with patch.object(stream, operation, side_effect=fault) as fail, pytest.raises(StdioError) as caught:
        _run(reader, writer, app_name="test")
    assert caught.value.error is code
    assert caught.value.__cause__ is fault
    assert "private-marker" not in str(caught.value)
    fail.assert_called_once()
    assert not reader.closed and not writer.closed
    if operation == "flush":
        assert len(writer.getvalue().splitlines()) == 1
    else:
        assert not writer.getvalue()


def test_partial_output_cannot_be_followed_by_an_error_response() -> None:
    reader, writer = BytesIO(_INFO * 2), BytesIO()
    original = writer.write

    def fail_after_prefix(data: memoryview) -> int:
        if writer.tell():
            raise BrokenPipeError("private-marker")
        return original(data[:4])

    with patch.object(writer, "write", side_effect=fail_after_prefix) as write, pytest.raises(StdioError) as caught:
        _run(reader, writer, app_name="test")
    assert caught.value.error is StdioCode.OUTPUT_CLOSED
    assert writer.getvalue() == b'{"js'
    assert write.call_count == 2
    assert reader.read() == _INFO
