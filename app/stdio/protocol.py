"""解析单条 JSON-RPC 消息，将公开结果一次编码为完整的 UTF-8 行。"""

import json
import logging
import math
from dataclasses import dataclass
from typing import Never, TypeGuard

from app.stdio.codes import RpcCode, StdioCode

_logger = logging.getLogger(__name__)

type RequestId = str | int | None
type Result = dict[str, object] | RpcCode


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class Request:
    """显式 null 仍是请求，只有缺少 id 字段才是通知。"""

    method: str
    params: object
    request_id: RequestId
    notification: bool


def is_request_id(value: object) -> TypeGuard[RequestId]:
    """请求和取消目标使用相同的标识规则，布尔值不能与整数共用键。"""
    return value is None or type(value) in (str, int)


class _DuplicateFieldError(ValueError):
    """同一 JSON 对象不允许出现重复字段。"""


def _unique_fields(
    pairs: list[tuple[str, object]],
) -> dict[str, object]:
    fields: dict[str, object] = {}

    for name, value in pairs:
        if name in fields:
            raise _DuplicateFieldError

        fields[name] = value

    return fields


def _reject_constant(_value: str) -> Never:
    raise ValueError("非法 JSON 数值")


def _finite_float(value: str) -> float:
    number = float(value)

    if not math.isfinite(number):
        raise ValueError("JSON 数值超出支持范围")

    return number


def decode_request(line: bytes) -> Request | RpcCode:
    """外层格式错误单独响应，具体方法负责参数校验。"""
    try:
        data = json.loads(
            line.decode("utf-8"),
            object_pairs_hook=_unique_fields,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )

    except _DuplicateFieldError:
        return RpcCode.INVALID_REQUEST

    except ValueError, RecursionError:
        return RpcCode.PARSE_ERROR

    if not isinstance(data, dict) or data.get("jsonrpc") != "2.0":
        return RpcCode.INVALID_REQUEST

    method = data.get("method")
    request_id = data.get("id")

    if not isinstance(method, str) or not is_request_id(request_id):
        return RpcCode.INVALID_REQUEST

    return Request(
        method=method,
        params=data.get("params", {}),
        request_id=request_id,
        notification="id" not in data,
    )


def _encode(request_id: RequestId, result: Result) -> bytes:
    response: dict[str, object] = {"jsonrpc": "2.0", "id": request_id}

    if isinstance(result, RpcCode):
        response["error"] = {"code": result.code, "message": result.message}
    else:
        response["result"] = result

    payload = json.dumps(response, allow_nan=False, separators=(",", ":"))
    return (payload + "\n").encode("utf-8")


def encode_response(request_id: RequestId, result: Result) -> bytes:
    """写出任何字节前完成编码，失败时只返回固定错误和原始标识。"""
    try:
        return _encode(request_id, result)
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        _logger.error(
            "stdio.encode_failed",
            extra={"error_type": type(exc).__name__, "diagnostic": StdioCode.ENCODE_FAILED},
        )
        return _encode(request_id, RpcCode.INTERNAL_ERROR)
