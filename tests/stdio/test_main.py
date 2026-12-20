"""通过独立子进程验证源码入口、退出码以及标准流隔离。"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_INFO = b'{"jsonrpc":"2.0","id":1,"method":"system.info"}\n'
_SETUP = """
import runpy
import sys
from pathlib import Path
from app.bootstrap import build

directory = Path(sys.argv[1])
build.default_config_file = lambda: directory / "config.toml"
"""


def _command(tmp_path: Path, *, setup: str = "") -> list[str]:
    # 子进程不继承 pytest 的 monkeypatch，在执行入口前注入测试所需的故障。
    script = _SETUP + setup + '\nrunpy.run_path("main.py", run_name="__main__")'
    return [sys.executable, "-B", "-c", script, str(tmp_path)]


def test_start_and_exit(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text('[app]\nname = "local"', encoding="utf-8")
    result = subprocess.run(_command(tmp_path), cwd=_ROOT, input=_INFO, capture_output=True, timeout=10)

    assert result.returncode == 0
    assert result.stderr == b""
    assert json.loads(result.stdout)["result"] == {"name": "local"}


def test_debug_logs_are_separate_from_responses(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text('[logging]\nlevel = "DEBUG"', encoding="utf-8")
    result = subprocess.run(_command(tmp_path), cwd=_ROOT, input=_INFO, capture_output=True, timeout=10)

    assert result.returncode == 0
    assert json.loads(result.stdout) == {"jsonrpc": "2.0", "id": 1, "result": {"name": "my-agent"}}
    logs = [json.loads(line) for line in result.stderr.splitlines()]
    assert [item["event"] for item in logs] == ["stdio.started", "stdio.eof"]
    assert all(item["level"] == "DEBUG" and item["logger"] == "app.stdio" for item in logs)


@pytest.mark.parametrize(
    ("content", "error_type"),
    [
        (b"[invalid", "TOMLDecodeError"),
        (b'[logging]\nlevel = "TRACE"', "ValidationError"),
    ],
)
def test_config_error_before_startup(tmp_path: Path, content: bytes, error_type: str) -> None:
    (tmp_path / "config.toml").write_bytes(content)
    result = subprocess.run(_command(tmp_path), cwd=_ROOT, input=_INFO, capture_output=True, timeout=10)

    assert result.returncode == 1
    assert result.stdout == b""
    record = json.loads(result.stderr)
    assert record["level"] == "ERROR"
    assert record["event"] == "config.load_failed"
    assert record["error_type"] == error_type


@pytest.mark.parametrize(
    ("failure", "event"),
    [("PermissionError", "runtime.data_dir_failed"), ("TypeError", "stdio.unexpected_error")],
)
def test_startup_error_is_logged_once(tmp_path: Path, failure: str, event: str) -> None:
    setup = f"""
def fail():
    raise {failure}("private-startup-marker")

build.default_config_file = fail
"""
    result = subprocess.run(_command(tmp_path, setup=setup), cwd=_ROOT, input=_INFO, capture_output=True, timeout=10)

    assert result.returncode == 1
    assert not result.stdout
    assert b"private-startup-marker" not in result.stderr
    record = json.loads(result.stderr)
    assert record["event"] == event
    assert record["error_type"] == failure
    assert record["level"] == "ERROR"


def test_dispatch_failures_are_isolated(tmp_path: Path) -> None:
    setup = """
from app.stdio import server

dispatch = server._dispatch

def fail_selected(method, params, app_name):
    if method == "fail.request":
        raise OSError("private-request-marker")
    if method == "fail.notification":
        raise RuntimeError("private-notification-marker")
    return dispatch(method, params, app_name)

server._dispatch = fail_selected
"""
    request = b'{"jsonrpc":"2.0","method":"fail.request","id":0}\n'
    notification = b'{"jsonrpc":"2.0","method":"fail.notification"}\n'
    result = subprocess.run(
        _command(tmp_path, setup=setup),
        cwd=_ROOT,
        input=request + notification + _INFO,
        capture_output=True,
        timeout=10,
    )

    assert result.returncode == 0
    assert b"private-" not in result.stdout + result.stderr
    failure, success = map(json.loads, result.stdout.splitlines())
    assert failure == {"jsonrpc": "2.0", "id": 0, "error": {"code": -32603, "message": "Internal error"}}
    assert success == {"jsonrpc": "2.0", "id": 1, "result": {"name": "my-agent"}}
    records = [json.loads(line) for line in result.stderr.splitlines()]
    assert [item["error_type"] for item in records] == ["OSError", "RuntimeError"]
    assert all(item["event"] == "stdio.request_failed" for item in records)


def test_oversized_line_logs_failure(tmp_path: Path) -> None:
    data = b"x" * (1024 * 1024 + 1)

    result = subprocess.run(_command(tmp_path), cwd=_ROOT, input=data, capture_output=True, timeout=10)

    assert result.returncode == 1
    assert result.stdout == b""
    assert json.loads(result.stderr)["event"] == "stdio.line_too_large"


def test_config_error_keeps_input_private(tmp_path: Path) -> None:
    marker = b"private-config-marker"
    (tmp_path / "config.toml").write_bytes(b'[app]\nname = "local"\n' + marker + b' = "invalid"\n')

    result = subprocess.run(_command(tmp_path), cwd=_ROOT, input=_INFO, capture_output=True, timeout=10)

    assert result.returncode == 1
    assert result.stdout == b""
    assert result.stderr
    assert marker not in result.stderr


@pytest.mark.parametrize("debug", [False, True], ids=["default", "debug"])
def test_parse_error_keeps_request_private(tmp_path: Path, debug: bool) -> None:
    if debug:
        (tmp_path / "config.toml").write_text('[logging]\nlevel = "DEBUG"', encoding="utf-8")
    marker = b"private-request-marker"
    data = b'{"params":"' + marker + b'"\n' + _INFO

    result = subprocess.run(_command(tmp_path), cwd=_ROOT, input=data, capture_output=True, timeout=10)

    assert result.returncode == 0
    assert marker not in result.stderr
    assert marker not in result.stdout
    error, reply = result.stdout.splitlines()
    assert json.loads(error)["error"]["code"] == -32700
    assert json.loads(reply)["id"] == 1


@pytest.mark.skipif(os.name != "posix", reason="验证 POSIX 管道断开时的退出行为")
def test_broken_pipe(tmp_path: Path) -> None:
    read_fd, write_fd = os.pipe()
    os.close(read_fd)

    with os.fdopen(write_fd, "wb") as writer:
        result = subprocess.run(
            _command(tmp_path), cwd=_ROOT, input=_INFO, stdout=writer, stderr=subprocess.PIPE, timeout=10
        )

    assert result.returncode == 1
    assert b"Exception ignored" not in result.stderr
    assert json.loads(result.stderr)["event"] == "stdio.output_closed"
