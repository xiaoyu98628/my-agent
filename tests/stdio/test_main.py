"""通过独立子进程验证源码入口、退出码以及标准流隔离。"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_INFO = b'{"jsonrpc":"2.0","id":1,"method":"system.info"}\n'
_START = """
import runpy
import sys
from pathlib import Path
from app.bootstrap import build

directory = Path(sys.argv[1])
build.data_dir = lambda: directory
runpy.run_path("main.py", run_name="__main__")
"""


def _command(tmp_path: Path) -> list[str]:
    return [sys.executable, "-B", "-c", _START, str(tmp_path)]


def test_start_and_exit(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text('[app]\nname = "local"', encoding="utf-8")
    result = subprocess.run(_command(tmp_path), cwd=_ROOT, input=_INFO, capture_output=True, timeout=10)

    assert result.returncode == 0
    assert result.stderr == b""
    assert json.loads(result.stdout)["result"] == {"name": "local"}


@pytest.mark.parametrize("bad_config", [True, False])
def test_failure(tmp_path: Path, bad_config: bool) -> None:
    if bad_config:
        (tmp_path / "config.toml").write_bytes(b"[invalid")

    data = _INFO if bad_config else b"x" * (1024 * 1024 + 1)

    result = subprocess.run(_command(tmp_path), cwd=_ROOT, input=data, capture_output=True, timeout=10)

    assert result.returncode == 1
    assert result.stdout == b""
    assert result.stderr


def test_config_error_keeps_input_private(tmp_path: Path) -> None:
    marker = b"private-config-marker"
    (tmp_path / "config.toml").write_bytes(b'[app]\nname = "local"\n' + marker + b' = "invalid"\n')

    result = subprocess.run(_command(tmp_path), cwd=_ROOT, input=_INFO, capture_output=True, timeout=10)

    assert result.returncode == 1
    assert result.stdout == b""
    assert result.stderr
    assert marker not in result.stderr


def test_parse_error_keeps_request_private(tmp_path: Path) -> None:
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
