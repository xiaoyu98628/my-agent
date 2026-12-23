"""验证 Alembic 原生异常传播、迁移失败后的事务状态和连接池日志保护。"""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.exc import OperationalError

from app.runtime import paths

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


def _assert_native_failure(result: subprocess.CompletedProcess[bytes], error: bytes) -> None:
    # 核对异常类型和输出流，避免依赖完整报错文案和堆栈格式。
    assert result.returncode != 0
    assert result.stdout == b""
    assert error + b":" in result.stderr


@pytest.mark.parametrize("args", [("current",), ("upgrade", "head", "--sql")], ids=["online", "offline"])
@pytest.mark.parametrize(
    ("content", "error"),
    [
        ('[app]\nprivate-field="private-value"', b"ValidationError"),
        ("[private-broken", b"TOMLDecodeError"),
        ('[database.sqlite]\npath="../private-marker"', b"ConfigError"),
    ],
    ids=["unknown-field", "invalid-toml", "unsafe-path"],
)
def test_cli_invalid_config_stops_before_migration(
    tmp_path: Path, content: str, args: tuple[str, ...], error: bytes
) -> None:
    directory = tmp_path / "state"
    directory.mkdir()
    (directory / "config.toml").write_text(content, encoding="utf-8")
    result = _run(directory, *args)
    _assert_native_failure(result, error)
    assert b"private-value" not in result.stderr
    assert not (directory / "my-agent.sqlite3").exists()
    assert not (tmp_path / "private-marker").exists()


def test_cli_connection_failure_does_not_print_password(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        '[database]\ndriver="postgresql"\n[database.postgresql]\n'
        'username="demo"\ndatabase="demo"\nschema_name="demo"\npassword="private-password"',
        encoding="utf-8",
    )
    result = _run(tmp_path, "current")
    _assert_native_failure(result, b"ConnectionRefusedError")
    assert b"private-password" not in result.stderr
    assert not (tmp_path / "my-agent.sqlite3").exists()


def test_cli_rejects_extra_arguments_without_echoing_them(tmp_path: Path) -> None:
    result = _run(tmp_path, "-x", "private-arg=private", "current")
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "不接受 -x".encode() in output
    assert b"private" not in output and b"Traceback" not in output
    assert not (tmp_path / "my-agent.sqlite3").exists()


def test_cli_missing_driver_fails_before_creating_database(tmp_path: Path) -> None:
    # 只在子进程中模拟 SQLite 异步驱动未安装。
    result = _run(tmp_path, "current", setup='sys.modules["aiosqlite"] = None\n')
    _assert_native_failure(result, b"ModuleNotFoundError")
    assert b"aiosqlite" in result.stderr
    assert not (tmp_path / "my-agent.sqlite3").exists()


def test_version_query_failure_propagates_to_api_and_cli(project_config: Config) -> None:
    # SQLite 允许视图引用不存在的表，实际读取版本时才报告底层表名。
    directory = paths.data_dir()
    directory.mkdir()
    with closing(sqlite3.connect(directory / "my-agent.sqlite3")) as connection:
        connection.execute("CREATE VIEW alembic_version AS SELECT version_num FROM private_source")

    with pytest.raises(OperationalError) as failure:
        command.current(project_config)
    assert isinstance(failure.value.driver_exception, sqlite3.OperationalError)
    assert "private_source" in str(failure.value.driver_exception)

    result = _run(directory, "current")
    _assert_native_failure(result, b"OperationalError")


def test_cli_commit_failure_rolls_back_schema_and_version(project_config: Config) -> None:
    # 只有最终提交才检查这个外键，让真实迁移先完成建表和版本写入。
    directory = paths.data_dir()
    directory.mkdir()
    database = directory / "my-agent.sqlite3"
    with closing(sqlite3.connect(database)) as connection:
        connection.executescript("""
            CREATE TABLE allowed_versions (id VARCHAR(32) PRIMARY KEY);
            CREATE TABLE alembic_version (
                version_num VARCHAR(32) NOT NULL PRIMARY KEY
                    REFERENCES allowed_versions(id) DEFERRABLE INITIALLY DEFERRED
            );
        """)

    result = _run(directory, "upgrade", "head")
    _assert_native_failure(result, b"IntegrityError")
    assert b"FOREIGN KEY" in result.stderr
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchall() == []
        tables = connection.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")
        assert {row[0] for row in tables} == {"alembic_version", "allowed_versions"}

        # 只放行最终版本，验证中间版本和建表操作在同一事务中提交。
        head = ScriptDirectory.from_config(project_config).get_current_head()
        assert head is not None
        connection.execute("INSERT INTO allowed_versions VALUES (?)", (head,))
        connection.commit()

    retry = _run(directory, "upgrade", "head")
    assert retry.returncode == 0, retry.stderr
    command.current(project_config, check_heads=True)


def test_cli_dispose_failure_propagates_after_successful_query(tmp_path: Path) -> None:
    setup = """
dispose = AsyncEngine.dispose
async def fail(engine):
    await dispose(engine)
    raise OSError("private-dispose")
AsyncEngine.dispose = fail
"""
    result = _run(tmp_path, "current", setup=setup)
    _assert_native_failure(result, b"OSError")
    assert (tmp_path / "my-agent.sqlite3").is_file()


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
