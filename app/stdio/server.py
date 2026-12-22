"""逐行处理 JSON-RPC 请求，隔离单次请求失败与标准流故障。"""

import json
import logging
from typing import BinaryIO, Never

from app.errors.base import AppError
from app.stdio.codes import RpcCode, StdioCode
from app.stdio.errors import MessageTooLargeError, StdioError

_logger = logging.getLogger(__name__)

_MAX_LINE_BYTES = 1024 * 1024

type RequestId = str | int | None
type Response = dict[str, object]


def _reject_constant(_value: str) -> Never:
    raise ValueError("非法 JSON 数值")


def _error(
    error: RpcCode,
    request_id: RequestId = None,
) -> Response:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {
            "code": error.code,
            "message": error.message,
        },
    }


def _dispatch(
    method: str,
    params: object,
    app_name: str,
) -> dict[str, object] | RpcCode:
    if method != "system.info":
        return RpcCode.METHOD_NOT_FOUND

    if params != {}:
        return RpcCode.INVALID_PARAMS

    return {
        "name": app_name,
    }


def _handle(
    line: bytes,
    app_name: str,
) -> Response | None:
    try:
        request = json.loads(
            line.decode("utf-8"),
            parse_constant=_reject_constant,
        )
    except ValueError, RecursionError:
        return _error(RpcCode.PARSE_ERROR)

    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return _error(RpcCode.INVALID_REQUEST)

    method = request.get("method")
    request_id = request.get("id")

    if not isinstance(method, str) or isinstance(request_id, bool):
        return _error(RpcCode.INVALID_REQUEST)

    if request_id is not None and not isinstance(request_id, str | int):
        return _error(RpcCode.INVALID_REQUEST)

    try:
        result = _dispatch(
            method,
            request.get("params", {}),
            app_name,
        )

    except MemoryError:
        raise

    except Exception as exc:
        # 已知应用错误保留内部错误码。
        # 当前方法没有允许公开的业务错误。
        code = exc.error if isinstance(exc, AppError) else StdioCode.REQUEST_FAILED

        _logger.error(
            "stdio.request_failed",
            extra={
                "error_type": type(exc).__name__,
                "diagnostic": code,
            },
        )

        result = RpcCode.INTERNAL_ERROR

    # 只按 id 是否存在判断通知。
    # 显式 null、0 和空字符串均需要响应。
    if "id" not in request:
        return None

    if isinstance(result, RpcCode):
        return _error(
            result,
            request_id,
        )

    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": result,
    }


def _encode(response: Response) -> bytes:
    payload = json.dumps(
        response,
        allow_nan=False,
        separators=(",", ":"),
    )

    return (payload + "\n").encode("utf-8")


def _encode_response(response: Response) -> bytes:
    # 必须在写入任何字节前完成编码，
    # 避免把错误响应拼到半条消息后面。
    try:
        return _encode(response)

    except (
        TypeError,
        ValueError,
        OverflowError,
        RecursionError,
    ) as exc:
        _logger.error(
            "stdio.encode_failed",
            extra={
                "error_type": type(exc).__name__,
                "diagnostic": StdioCode.ENCODE_FAILED,
            },
        )

        request_id = response["id"]

        if request_id is not None and not isinstance(request_id, str | int):
            request_id = None

        return _encode(
            _error(
                RpcCode.INTERNAL_ERROR,
                request_id,
            )
        )


def _read_line(reader: BinaryIO) -> bytes:
    try:
        line = reader.readline(_MAX_LINE_BYTES + 1)

    except (OSError, ValueError) as exc:
        raise StdioError(StdioCode.READ_FAILED) from exc

    if len(line) > _MAX_LINE_BYTES:
        raise MessageTooLargeError

    return line


def _write_response(
    writer: BinaryIO,
    payload: bytes,
) -> None:
    try:
        remaining = memoryview(payload)

        while remaining:
            written = writer.write(remaining)

            if written is None or not 0 < written <= len(remaining):
                raise StdioError(StdioCode.WRITE_FAILED)

            remaining = remaining[written:]

        writer.flush()

    except BrokenPipeError as exc:
        raise StdioError(StdioCode.OUTPUT_CLOSED) from exc

    except (OSError, ValueError) as exc:
        raise StdioError(StdioCode.WRITE_FAILED) from exc


def serve(
    reader: BinaryIO,
    writer: BinaryIO,
    *,
    app_name: str,
) -> None:
    """使用阻塞式二进制流，EOF 正常返回，传输失败抛出 StdioError。流由调用方关闭。"""
    while line := _read_line(reader):
        if not line.strip():
            continue

        response = _handle(
            line,
            app_name,
        )

        if response is not None:
            _write_response(
                writer,
                _encode_response(response),
            )
