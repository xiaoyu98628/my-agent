"""定义 stdio 方法和事件，处理 JSON-RPC 消息编解码与大小限制。"""

import json
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum, unique
from typing import Never, TypeGuard

from app.stdio.codes import RpcCode, StdioCode

_logger = logging.getLogger(__name__)

MAX_OUTPUT_BYTES = 1024 * 1024
MAX_ID_CHARS = 128

type RequestId = str | int | None

type Emit = Callable[[bytes], Awaitable[None]]


class OutputLimitError(ValueError):
    """当前事件或响应超过协议允许的最大长度。"""


@unique
class ControlMethod(StrEnum):
    """由连接所有者处理，不占用普通业务任务容量。"""

    CANCEL = "request.cancel"
    SHUTDOWN = "system.shutdown"


@unique
class Method(StrEnum):
    """允许客户端调用的普通 RPC 方法。"""

    INFO = "system.info"

    GROUP_CREATE = "workspace.group.create"
    GROUP_LIST = "workspace.group.list"
    GROUP_RENAME = "workspace.group.rename"
    GROUP_DELETE = "workspace.group.delete"

    WORKSPACE_CREATE = "workspace.create"
    WORKSPACE_GET = "workspace.get"
    WORKSPACE_LIST = "workspace.list"
    WORKSPACE_UPDATE = "workspace.update"
    WORKSPACE_CHANGE_STATE = "workspace.change_state"

    CREDENTIAL_CREATE = "credential.create"
    CREDENTIAL_GET = "credential.get"
    CREDENTIAL_REPLACE = "credential.replace_source"
    CREDENTIAL_DELETE = "credential.delete"

    PROVIDER_CREATE = "provider.create"
    PROVIDER_GET = "provider.get"
    PROVIDER_LIST = "provider.list"
    PROVIDER_UPDATE = "provider.update"
    PROVIDER_DELETE = "provider.delete"

    MODEL_CREATE = "model.create"
    MODEL_GET = "model.get"
    MODEL_LIST = "model.list"
    MODEL_UPDATE = "model.update"
    MODEL_ENABLE = "model.set_enabled"
    MODEL_DELETE = "model.delete"
    MODEL_CHECK = "model.check"

    INFERENCE_INVOKE = "inference.invoke"
    INFERENCE_STREAM = "inference.stream"


@unique
class Event(StrEnum):
    """由服务端主动发出的通知。"""

    INFERENCE_DELTA = "inference.delta"


@dataclass(frozen=True, slots=True, repr=False)
class RpcFailure:
    """携带已经完成安全筛选的公开错误数据。"""

    error: RpcCode
    data: dict[str, object]


type Result = dict[str, object] | RpcCode | RpcFailure


@dataclass(
    frozen=True,
    slots=True,
    kw_only=True,
    repr=False,
)
class Request:
    """缺少 ID 表示通知，显式 null 仍表示请求。"""

    method: str
    params: object
    request_id: RequestId
    notification: bool

    emit: Emit | None = field(
        default=None,
        compare=False,
    )


type Handler = Callable[[Request], Awaitable[Result]]


def is_request_id(value: object) -> TypeGuard[RequestId]:
    """请求和取消操作使用相同的 ID 校验规则。"""
    if type(value) is str:
        return len(value) <= MAX_ID_CHARS

    return value is None or type(value) is int


class _DuplicateFieldError(ValueError):
    """同一个 JSON 对象中出现重复字段。"""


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


def decode_request(
    line: bytes,
) -> Request | RpcCode:
    """检查 JSON-RPC 外层结构，业务参数交给对应方法处理。"""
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

    if not isinstance(data, dict):
        return RpcCode.INVALID_REQUEST

    if data.get("jsonrpc") != "2.0":
        return RpcCode.INVALID_REQUEST

    method = data.get("method")
    request_id = data.get("id")

    if not isinstance(method, str):
        return RpcCode.INVALID_REQUEST

    if not is_request_id(request_id):
        return RpcCode.INVALID_REQUEST

    return Request(
        method=method,
        params=data.get("params", {}),
        request_id=request_id,
        notification="id" not in data,
    )


def _encode_message(
    message: dict[str, object],
) -> bytes:
    """按实际编码字节数限制输出，换行符也计入长度。"""
    encoder = json.JSONEncoder(
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    )

    data = bytearray()

    for part in encoder.iterencode(message):
        # ensure_ascii=True 保证编码结果中的每个字符占一个字节。
        if len(data) + len(part) + 1 > MAX_OUTPUT_BYTES:
            raise OutputLimitError

        data.extend(part.encode("ascii"))

    data.append(10)

    return bytes(data)


def _encode(
    request_id: RequestId,
    result: Result,
) -> bytes:
    response: dict[str, object] = {
        "jsonrpc": "2.0",
        "id": request_id,
    }

    if isinstance(result, RpcCode):
        response["error"] = {
            "code": result.code,
            "message": result.message,
        }

    elif isinstance(result, RpcFailure):
        response["error"] = {
            "code": result.error.code,
            "message": result.error.message,
            "data": result.data,
        }

    else:
        response["result"] = result

    return _encode_message(response)


def encode_response(
    request_id: RequestId,
    result: Result,
) -> bytes:
    """在写入前完成编码，失败时返回固定协议错误。"""
    try:
        return _encode(request_id, result)

    except OutputLimitError:
        return _encode(
            request_id,
            RpcCode.OUTPUT_LIMIT,
        )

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

        return _encode(
            request_id,
            RpcCode.INTERNAL_ERROR,
        )


def encode_notification(
    method: str,
    params: dict[str, object],
) -> bytes:
    """编码完整服务端通知，超限由业务协议适配器处理。"""
    return _encode_message(
        {
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        }
    )
