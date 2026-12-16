"""通过标准输入输出处理单条 JSON-RPC 请求。"""

import json
import logging
from typing import BinaryIO, Never

from app.stdio.errors import RpcError

_logger = logging.getLogger(__name__)
_MAX_LINE_BYTES = 1024 * 1024

type RequestId = str | int | None
type Response = dict[str, object]


class MessageTooLargeError(ValueError):
    """客户端发送的单行消息超出限制。"""


def _reject_constant(value: str) -> Never:
    raise ValueError(f"非法 JSON 数值：{value}")


def _error(error: RpcError, request_id: RequestId = None) -> Response:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": error.code, "message": error.message},
    }


def _dispatch(method: str, params: object, app_name: str) -> dict[str, object] | RpcError:
    if method != "system.info":
        return RpcError.METHOD_NOT_FOUND

    if params != {}:
        return RpcError.INVALID_PARAMS

    return {"name": app_name}


def _handle(line: bytes, app_name: str) -> Response | None:
    try:
        request = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
    except ValueError, RecursionError:
        return _error(RpcError.PARSE_ERROR)

    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return _error(RpcError.INVALID_REQUEST)

    method = request.get("method")
    request_id = request.get("id")

    if not isinstance(method, str) or isinstance(request_id, bool):
        return _error(RpcError.INVALID_REQUEST)

    if request_id is not None and not isinstance(request_id, str | int):
        return _error(RpcError.INVALID_REQUEST)

    try:
        result = _dispatch(method, request.get("params", {}), app_name)
    except MemoryError:
        raise
    except Exception as exc:
        _logger.error("stdio.request_failed", extra={"error_type": type(exc).__name__})
        result = RpcError.INTERNAL_ERROR

    # 通知仍然执行，但成功和失败都不发送响应。
    if "id" not in request:
        return None

    if isinstance(result, RpcError):
        return _error(result, request_id)

    return {"jsonrpc": "2.0", "id": request_id, "result": result}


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
