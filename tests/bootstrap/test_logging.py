"""验证应用日志的输出范围、字段选择和重复初始化行为。"""

import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from io import StringIO

import pytest

from app.bootstrap.diagnostics import startup_diagnostic
from app.bootstrap.logging import configure_logging
from app.stdio.codes import RpcCode, StdioCode
from app.storage.codes import DatabaseCode
from app.storage.errors import DatabaseConnectionError


@pytest.fixture
def app_logger() -> Iterator[logging.Logger]:
    """隔离进程共享的 app 记录器，测试结束后恢复原有配置。"""
    logger = logging.getLogger("app")
    original = tuple(logger.handlers)
    level, propagate = logger.level, logger.propagate
    for handler in original:
        logger.removeHandler(handler)

    try:
        yield logger
    finally:
        for handler in tuple(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        for handler in original:
            logger.addHandler(handler)
        logger.setLevel(level)
        logger.propagate = propagate


def test_child_logs_once_without_reaching_root(app_logger: logging.Logger, caplog: pytest.LogCaptureFixture) -> None:
    stream = StringIO()
    configure_logging(stream)
    child = app_logger.getChild("example")
    child.debug("example.debug")
    child.info("example.started")

    [line] = stream.getvalue().splitlines()
    record = json.loads(line)
    assert datetime.fromisoformat(record["time"]).tzinfo == UTC
    assert record["logger"] == "app.example"
    assert record["level"] == "INFO"
    assert record["event"] == "example.started"
    assert "error_type" not in record
    assert not any(item.name == child.name for item in caplog.records)


def test_reconfigure_replaces_only_owned_handler(app_logger: logging.Logger) -> None:
    external, first, second = StringIO(), StringIO(), StringIO()
    app_logger.addHandler(logging.StreamHandler(external))
    configure_logging(first)
    configure_logging(second)
    app_logger.warning("example.retry")

    assert first.getvalue() == ""
    assert json.loads(second.getvalue())["event"] == "example.retry"
    assert external.getvalue().splitlines() == ["example.retry"]


def test_exception_details_and_unapproved_fields_are_omitted(app_logger: logging.Logger) -> None:
    stream = StringIO()
    configure_logging(stream)
    try:
        raise ValueError("private-exception-marker")
    except ValueError as exc:
        app_logger.exception("example.failed", extra={"error_type": type(exc).__name__, "body": "private-body-marker"})

    output = stream.getvalue()
    assert "private-exception-marker" not in output
    assert "private-body-marker" not in output
    record = json.loads(output)
    assert record["error_type"] == "ValueError"
    assert record["event"] == "example.failed"


def test_arbitrary_diagnostic_dictionary_is_ignored(app_logger: logging.Logger) -> None:
    stream = StringIO()
    configure_logging(stream)
    app_logger.error("config.load_failed", extra={"diagnostic": {"message": "private-marker"}})
    assert "private-marker" not in stream.getvalue()
    assert "message" not in json.loads(stream.getvalue())


def test_private_details_never_become_diagnostic_fields(app_logger: logging.Logger) -> None:
    stream = StringIO()
    configure_logging(stream)
    exc = DatabaseConnectionError(
        DatabaseCode.CONNECTION_FAILED, params={"note": "private-param"}, detail="private-detail"
    )
    app_logger.error("database.open_failed", extra={"diagnostic": startup_diagnostic(exc)})
    assert "private" not in stream.getvalue()
    assert json.loads(stream.getvalue())["message"] == exc.message


def test_runtime_diagnostic_only_accepts_internal_codes(app_logger: logging.Logger) -> None:
    stream = StringIO()
    configure_logging(stream)
    error = DatabaseConnectionError(DatabaseCode.CONNECTION_FAILED, detail="private-marker")
    for diagnostic in (StdioCode.ENCODE_FAILED, RpcCode.INTERNAL_ERROR, error):
        app_logger.error("example.failed", extra={"diagnostic": diagnostic, "field": "private-field"})

    output = stream.getvalue()
    assert "private" not in output
    runtime, protocol, exception = map(json.loads, output.splitlines())
    assert runtime["error_code"] == "stdio.encode_failed"
    assert runtime["error_kind"] == "internal"
    assert runtime["message"] == StdioCode.ENCODE_FAILED.message
    assert not {"field", "line", "column", "error_count"}.intersection(runtime)
    for ignored in (protocol, exception):
        assert not {"error_code", "error_kind", "message"}.intersection(ignored)
