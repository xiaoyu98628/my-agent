"""为应用日志配置单行 JSON 输出。"""

import json
import logging
from datetime import UTC, datetime
from typing import TextIO

from app.bootstrap.diagnostics import StartupDiagnostic
from app.errors.codes import ErrorCode

_HANDLER_NAME = "my-agent.stream"


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        """仅输出约定字段，不展开异常、请求或完整日志记录。"""
        payload: dict[str, object] = {
            "time": datetime.fromtimestamp(
                record.created,
                UTC,
            ).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }

        error_type = getattr(record, "error_type", None)

        if isinstance(error_type, str):
            payload["error_type"] = error_type

        diagnostic = getattr(record, "diagnostic", None)

        error = diagnostic.error if isinstance(diagnostic, StartupDiagnostic) else diagnostic

        if isinstance(error, ErrorCode):
            payload["error_code"] = error.code
            payload["error_kind"] = error.kind.value
            payload["message"] = error.message

        if isinstance(diagnostic, StartupDiagnostic):
            for key in (
                "field",
                "error_count",
                "line",
                "column",
            ):
                value = getattr(diagnostic, key)

                if value is not None:
                    payload[key] = value

        return json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
        )


def configure_logging(stream: TextIO) -> logging.Logger:
    """在进程启动时配置 app 命名空间，保留其他组件的处理器。"""
    logger = logging.getLogger("app")

    logger.setLevel(logging.INFO)
    logger.propagate = False

    for old in tuple(logger.handlers):
        if old.name == _HANDLER_NAME:
            logger.removeHandler(old)
            old.close()

    handler = logging.StreamHandler(stream)

    handler.set_name(_HANDLER_NAME)
    handler.setFormatter(_JsonFormatter())

    logger.addHandler(handler)

    return logger
