"""在隔离子进程中验证 Alembic 配置、连接和释放失败的输出以及连接池日志保护。"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SETUP = """
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch
from app.runtime import paths
from sqlalchemy.ext.asyncio import AsyncEngine

paths.data_dir = lambda: Path(sys.argv[1])
"""
_CLI = """
from alembic.config import main

with patch("asyncpg.connect", new_callable=AsyncMock, side_effect=ConnectionRefusedError("private-connect")):
    main(argv=["-c", "app/storage/alembic.ini", *sys.argv[2:]])
"""


def _run(tmp_path: Path, *args: str, setup: str = "", entry: str = _CLI) -> subprocess.CompletedProcess[bytes]:
    # Alembic 的 fileConfig 会改变进程日志配置，由子进程独立运行各入口。
    return subprocess.run(
        [sys.executable, "-B", "-c", _SETUP + setup + entry, str(tmp_path), *args],
        cwd=_ROOT,
        input=b"",
        capture_output=True,
        timeout=10,
    )


@pytest.mark.parametrize(
    ("content", "args", "message"),
    [
        ('[app]\nprivate-field="private-value"', ["current"], "无法加载数据库配置"),
        ('[app]\nprivate-field="private-value"', ["upgrade", "head", "--sql"], "无法加载数据库配置"),
        ("[private-broken", ["current"], "无法加载数据库配置"),
        ("", ["-x", "private-arg=private", "current"], "不接受 -x"),
        (
            '[database]\ndriver="postgresql"\n[database.postgresql]\nusername="demo"\ndatabase="demo"\nschema_name="demo"',
            ["current"],
            "无法连接数据库或取得迁移锁",
        ),
        ('[database.sqlite]\npath="../private-marker"', ["current"], "SQLite 路径必须相对于应用数据目录"),
        (
            '[database.sqlite]\npath="../private-marker"',
            ["upgrade", "head", "--sql"],
            "SQLite 路径必须相对于应用数据目录",
        ),
    ],
)
def test_cli_diagnostics_are_fixed(tmp_path: Path, content: str, args: list[str], message: str) -> None:
    (tmp_path / "config.toml").write_text(content, encoding="utf-8")
    result = _run(tmp_path, *args)
    assert result.returncode != 0
    output = result.stdout + result.stderr
    assert message.encode() in output
    assert b"private" not in output and b"Traceback" not in output
    assert not (tmp_path / "my-agent.sqlite3").exists()


def test_cli_dispose_failure_is_a_command_error(tmp_path: Path) -> None:
    setup = """
dispose = AsyncEngine.dispose
async def fail(engine):
    await dispose(engine)
    raise OSError("private-dispose")
AsyncEngine.dispose = fail
"""
    result = _run(tmp_path, "current", setup=setup)
    assert result.returncode != 0
    output = result.stdout + result.stderr
    assert "释放数据库连接池失败".encode() in output
    assert b"private-dispose" not in output and b"Traceback" not in output


@pytest.mark.parametrize("stdio", [False, True], ids=["alembic", "stdio"])
def test_driver_close_log_sanitized_in_both_processes(tmp_path: Path, stdio: bool) -> None:
    # 驱动关闭失败可能只由 SQLAlchemy 自行记录日志，dispose 本身正常返回。
    setup = """
from sqlalchemy.engine.default import DefaultDialect

close = DefaultDialect.do_close
def fail_after_close(self, connection):
    close(self, connection)
    raise OSError("private-driver-failure")
DefaultDialect.do_close = fail_after_close
"""
    if stdio:
        result = _run(tmp_path, setup=setup, entry="from app.stdio.main import main\nsys.exit(main())")
    else:
        result = _run(tmp_path, "current", setup=setup)
    assert result.returncode == 0
    assert result.stdout == b""
    assert b"private-" not in result.stderr and b"Traceback" not in result.stderr
    if stdio:
        record = json.loads(result.stderr)
        assert record["event"] == record["error_code"] == "database.pool_error"
        assert record["level"] == "ERROR"
        assert record["error_kind"] == "internal"
    else:
        assert result.stderr.count(b"database.pool_error") == 1
