"""验证请求标识、单行编码限制与超限响应的错误映射。"""

import json

import pytest

from app.stdio.codes import RpcCode
from app.stdio.protocol import (
    MAX_ID_CHARS,
    MAX_OUTPUT_BYTES,
    OutputLimitError,
    Request,
    decode_request,
    encode_notification,
    encode_response,
    is_request_id,
)
from tests.stdio.duplex import request_line


@pytest.mark.parametrize("length", [0, 1, 128, 129])
def test_request_id_character_limit(length: int) -> None:
    assert MAX_ID_CHARS == 128
    uid = "😀" * length
    request = decode_request(request_line(uid))
    # 取消通知使用同一个标识校验函数，按字符而不是编码字节数限制长度。
    assert is_request_id(uid) is (length <= 128)
    if length <= 128:
        assert isinstance(request, Request)
        assert request.request_id == uid
    else:
        assert request is RpcCode.INVALID_REQUEST


def test_response_limit_includes_newline_and_json_escaping() -> None:
    assert MAX_OUTPUT_BYTES == 1024 * 1024
    prefix = '你好😀"\n\\'
    fill = MAX_OUTPUT_BYTES - len(encode_response(1, {"text": prefix}))
    text = prefix + "a" * fill
    payload = encode_response(1, {"text": text})
    assert len(payload) == MAX_OUTPUT_BYTES
    assert payload.endswith(b"\n") and payload.count(b"\n") == 1
    assert json.loads(payload)["result"] == {"text": text}

    overflow = encode_response(1, {"text": text + "a"})
    assert json.loads(overflow) == {
        "jsonrpc": "2.0",
        "id": 1,
        "error": {"code": -32005, "message": "Output limit exceeded"},
    }


def test_notification_rejects_overflow_instead_of_truncating() -> None:
    empty = encode_notification("inference.delta", {"text": ""})
    text = "x" * (MAX_OUTPUT_BYTES - len(empty))
    payload = encode_notification("inference.delta", {"text": text})
    assert len(payload) == MAX_OUTPUT_BYTES
    assert json.loads(payload)["params"]["text"] == text
    with pytest.raises(OutputLimitError):
        encode_notification("inference.delta", {"text": text + "x"})
