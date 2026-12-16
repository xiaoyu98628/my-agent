"""通过标准输入输出处理单条 JSON-RPC 请求。"""

import json
from typing import BinaryIO, Never

_MAX_LINE_BYTES = 1024 * 1024

type RequestId = str | int | None
type Response = dict[str, object]


class MessageTooLargeError(ValueError):
    """客户端发送的单行消息超出限制。"""


def _reject_constant(value: str) -> Never:
    raise ValueError(f"非法 JSON 数值：{value}")


def _error(code: int, message: str, request_id: RequestId = None) -> Response:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _handle(line: bytes, app_name: str) -> Response | None:
    try:
        request = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
    except ValueError, RecursionError:
        return _error(-32700, "Parse error")

    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return _error(-32600, "Invalid Request")

    method = request.get("method")
    request_id = request.get("id")
    if not isinstance(method, str) or isinstance(request_id, bool):
        return _error(-32600, "Invalid Request")
    if request_id is not None and not isinstance(request_id, str | int):
        return _error(-32600, "Invalid Request")

    if method != "system.info":
        response = _error(-32601, "Method not found", request_id)
    elif request.get("params", {}) != {}:
        response = _error(-32602, "Invalid params", request_id)
    else:
        response = {"jsonrpc": "2.0", "id": request_id, "result": {"name": app_name}}

    # 通知也经过方法处理，只有带 id 的请求才发送响应。
    return response if "id" in request else None


def serve(reader: BinaryIO, writer: BinaryIO, *, app_name: str) -> None:
    """逐行处理请求，输入结束时返回，流的关闭由调用方负责。"""
    while line := reader.readline(_MAX_LINE_BYTES + 1):
        if len(line) > _MAX_LINE_BYTES:
            raise MessageTooLargeError
        if not line.strip():
            continue

        response = _handle(line, app_name)
        if response is None:
            continue

        payload = json.dumps(response, separators=(",", ":"))
        writer.write((payload + "\n").encode("utf-8"))
        writer.flush()