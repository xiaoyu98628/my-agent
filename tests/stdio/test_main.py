"""通过独立子进程验证源码入口、退出码以及标准流隔离。"""

import asyncio
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text

from app.config.database import DatabaseSettings
from app.storage.database import open_database
from tests.storage.schema_checks import check_schema_version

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


@pytest.fixture
def startup_command(
    tmp_path: Path, startup_settings: DatabaseSettings, migration_postgresql_config: Path | None
) -> list[str]:
    # 在子进程中观测真实连接池的释放，标记文件仅写入当前测试目录。
    setup = """
import asyncio
from sqlalchemy.ext.asyncio import AsyncEngine

open_database = build.open_database
dispose = AsyncEngine.dispose

def track_open(settings):
    global owner
    owner = asyncio.get_running_loop()
    return open_database(settings)

async def track_dispose(engine):
    assert asyncio.get_running_loop() is owner
    await dispose(engine)
    with (directory / "disposed").open("ab") as marker:
        marker.write(b"1")

build.open_database = track_open
AsyncEngine.dispose = track_dispose
"""
    if migration_postgresql_config is None:
        return _command(tmp_path, setup=setup)

    # 只传递专用测试配置的路径和本次分配的 schema，不复制密码到命令行或临时文件。
    assert startup_settings.postgresql is not None
    schema = startup_settings.postgresql.schema_name
    assert schema.startswith("agent_test_")
    setup += """
from functools import partial

target = build.Settings(config_file=Path(sys.argv[2]), database={"postgresql": {"schema_name": sys.argv[3]}}).database
assert target.driver == "postgresql" and target.postgresql.schema_name == sys.argv[3]
build.Settings = partial(build.Settings, database=target)
"""
    return [*_command(tmp_path, setup=setup), str(migration_postgresql_config), schema]


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", [False, True], ids=["eof", "sigint"])
async def test_committed_database_before_first_response(
    tmp_path: Path, startup_command: list[str], startup_settings: DatabaseSettings, interrupt: bool
) -> None:
    if interrupt and os.name != "posix":
        pytest.skip("仅在 POSIX 下向独立子进程发送 SIGINT")
    process = await asyncio.create_subprocess_exec(
        *startup_command,
        cwd=_ROOT,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(15):
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(_INFO)
            await process.stdin.drain()
            response = json.loads(await process.stdout.readline())
            assert response == {"jsonrpc": "2.0", "id": 1, "result": {"name": "my-agent"}}

            # 保持输入管道打开，从另一个连接确认迁移已提交，排除退出时才提交的情况。
            async with open_database(startup_settings) as observer:
                await check_schema_version(observer)
            assert process.returncode is None
            assert not await asyncio.to_thread((tmp_path / "disposed").exists)
            if interrupt:
                process.send_signal(signal.SIGINT)
                await process.wait()
            remaining, errors = await process.communicate()
            assert process.returncode == (130 if interrupt else 0)
            assert remaining == errors == b""
            assert await asyncio.to_thread((tmp_path / "disposed").read_bytes) == b"1"
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


@pytest.mark.asyncio
async def test_incompatible_schema_rejects_requests(
    tmp_path: Path, startup_command: list[str], startup_settings: DatabaseSettings
) -> None:
    async with open_database(startup_settings) as observer:
        async with observer.transaction() as session:
            await session.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)"))
            await session.execute(text("INSERT INTO alembic_version VALUES ('private-unknown-version')"))

        result = await asyncio.to_thread(
            subprocess.run, startup_command, cwd=_ROOT, input=_INFO, capture_output=True, timeout=10
        )
        assert result.returncode == 1 and result.stdout == b""
        assert isinstance(result.stderr, bytes)
        assert b"private-unknown-version" not in result.stderr
        record = json.loads(result.stderr)
        assert record["event"] == "database.schema_failed"
        assert record["error_type"] == "DatabaseSchemaError"
        assert record["error_code"] == "database.unknown_revision"
        assert record["error_kind"] == "failed_precondition"
        assert "不在应用迁移历史中" in record["message"]
        assert await asyncio.to_thread((tmp_path / "disposed").read_bytes) == b"1"
        async with observer.transaction() as session:
            assert await session.scalar(text("SELECT version_num FROM alembic_version")) == "private-unknown-version"


def test_connection_failure_logs_once_and_does_not_serve(tmp_path: Path) -> None:
    setup = """
from app.storage.codes import DatabaseCode
from app.storage.errors import DatabaseConnectionError

def fail(settings):
    raise DatabaseConnectionError(DatabaseCode.CONNECTION_FAILED, detail="private-connection-marker")

build.open_database = fail
"""
    result = subprocess.run(_command(tmp_path, setup=setup), cwd=_ROOT, input=_INFO, capture_output=True, timeout=10)
    assert result.returncode == 1 and result.stdout == b""
    assert b"private-connection-marker" not in result.stderr
    record = json.loads(result.stderr)
    assert record["event"] == "database.open_failed"
    assert record["error_type"] == "DatabaseConnectionError"
    assert record["error_code"] == "database.connection_failed"


def test_service_failure_survives_database_cleanup_failure(tmp_path: Path) -> None:
    setup = """
from app.stdio import server
from sqlalchemy.ext.asyncio import AsyncEngine

dispose = AsyncEngine.dispose

async def fail_request(*args, **kwargs):
    raise LookupError("private-service-marker")

async def fail_cleanup(engine):
    await dispose(engine)
    raise RuntimeError("private-cleanup-marker")

server.serve = fail_request
AsyncEngine.dispose = fail_cleanup
"""
    result = subprocess.run(_command(tmp_path, setup=setup), cwd=_ROOT, input=_INFO, capture_output=True, timeout=10)
    assert result.returncode == 1 and result.stdout == b""
    assert b"private-" not in result.stderr
    logs = [json.loads(line) for line in result.stderr.splitlines()]
    assert [(record["event"], record["error_type"]) for record in logs] == [
        ("database.dispose_failed", "RuntimeError"),
        ("stdio.unexpected_error", "LookupError"),
    ]
    assert logs[0]["error_code"] == "database.dispose_failed"
    assert logs[0]["error_kind"] == "internal"
    assert logs[0]["message"] == "释放数据库连接池失败"
    assert logs[1]["error_code"] == "runtime.unexpected_error"


def test_unhandled_app_error_logs_once_without_private_data(tmp_path: Path) -> None:
    # 模拟异常从整个服务传到进程入口，单次请求的错误由分发层自行处理。
    setup = """
from app.stdio import server
from app.storage.codes import DatabaseCode
from app.storage.errors import DatabaseOperationError

async def fail(*args, **kwargs):
    raise DatabaseOperationError(
        DatabaseCode.OPERATION_FAILED, detail="private-detail"
    ) from ValueError("private-cause")

server.serve = fail
"""
    result = subprocess.run(_command(tmp_path, setup=setup), cwd=_ROOT, input=_INFO, capture_output=True, timeout=10)
    assert result.returncode == 1
    assert result.stdout == b""
    assert b"private-" not in result.stderr
    [line] = result.stderr.splitlines()
    record = json.loads(line)
    assert record["level"] == "ERROR"
    assert record["logger"] == "app.stdio"
    assert record["event"] == "stdio.application_failed"
    assert record["error_type"] == "DatabaseOperationError"
    assert record["error_code"] == "database.operation_failed"
    assert record["error_kind"] == "internal"
    assert record["message"] == "数据库操作失败"
    assert not {"field", "error_count", "line", "column"}.intersection(record)


def test_runtime_timeout_is_not_a_startup_file_error(tmp_path: Path) -> None:
    setup = """
from app.stdio import server

async def fail(*args, **kwargs):
    raise TimeoutError("private-timeout")

server.serve = fail
"""
    result = subprocess.run(_command(tmp_path, setup=setup), cwd=_ROOT, input=_INFO, capture_output=True, timeout=10)
    assert result.returncode == 1 and result.stdout == b""
    assert b"private-timeout" not in result.stderr
    record = json.loads(result.stderr)
    assert record["event"] == "stdio.unexpected_error"
    assert record["error_type"] == "TimeoutError"
    assert record["error_code"] == "runtime.unexpected_error"
    assert record["error_kind"] == "internal"
    assert record["message"] == "应用发生未预期的内部错误"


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
    assert [item["event"] for item in logs] == ["stdio.started", "stdio.stopped"]
    assert all(item["level"] == "DEBUG" and item["logger"] == "app.stdio" for item in logs)


@pytest.mark.parametrize(
    ("content", "error_type", "code", "field", "count"),
    [
        (b"[invalid", "TOMLDecodeError", "toml.syntax", None, None),
        (b"private-marker\xff", "UnicodeDecodeError", "toml.encoding", None, None),
        (b'[logging]\nlevel = "TRACE"', "ValidationError", "config.log_level", "logging.level", 1),
        (b'[database]\npath="private-marker"', "ValidationError", "config.misplaced_sqlite_path", "database.path", 1),
        (b"[database.sqlite]\npath=123456789", "ValidationError", "config.invalid", "database.sqlite.path", 1),
        (b'[app]\nname=1\nprivate-marker="x"', "ValidationError", "config.invalid", "app.name", 2),
        (b'[database]\nsqlite="private-marker"', "ValidationError", "config.invalid", "database.sqlite", 1),
        (
            b'[database.postgresql]\ndatabase="demo"\nusername="private-marker"\nschema_name="public"\npassword=""',
            "ValidationError",
            "config.invalid",
            "database.postgresql.password",
            1,
        ),
        (b'[app]\nprivate-marker="x"', "ValidationError", "config.extra_forbidden", "app.<unknown>", 1),
        (b'private-marker="x"', "ValidationError", "config.extra_forbidden", None, 1),
        (
            b'[database.postgresql]\npassword="private-marker"',
            "ValidationError",
            "config.missing",
            "database.postgresql.database",
            3,
        ),
        (b'[database]\ndriver="postgresql"', "ValidationError", "config.postgresql", "database.postgresql", 1),
        (b'config_file="private-marker"', "ConfigError", "config.config_file", "config_file", None),
        (b'[database]\ndata_dir="private-marker"', "ConfigError", "config.data_dir", "database.data_dir", None),
        (
            b'[database.sqlite]\npath="../private-marker"',
            "ConfigError",
            "config.sqlite_relative",
            "database.sqlite.path",
            None,
        ),
    ],
)
def test_config_error_before_startup(
    tmp_path: Path, content: bytes, error_type: str, code: str, field: str | None, count: int | None
) -> None:
    (tmp_path / "config.toml").write_bytes(content)
    result = subprocess.run(_command(tmp_path), cwd=_ROOT, input=_INFO, capture_output=True, timeout=10)

    assert result.returncode == 1
    assert result.stdout == b""
    assert b"private-marker" not in result.stderr
    assert b"123456789" not in result.stderr
    [line] = result.stderr.splitlines()
    record = json.loads(line)
    assert record["level"] == "ERROR"
    assert record["event"] == "config.load_failed"
    assert record["error_type"] == error_type
    assert record["error_code"] == code
    assert record["error_kind"] == "invalid_argument"
    assert record["message"]
    assert record.get("field") == field
    assert record.get("error_count") == count
    if code == "toml.syntax":
        assert record["line"] == 1 and record["column"] > 0
    else:
        assert "line" not in record and "column" not in record
    if code == "config.misplaced_sqlite_path":
        assert "[database.sqlite]" in record["message"]
    if code == "config.invalid":
        assert record["message"] == "配置项未通过校验"


@pytest.mark.parametrize(
    ("failure", "event", "code", "kind"),
    [
        ("PermissionError", "runtime.data_dir_failed", "file.permission", "permission_denied"),
        ("TimeoutError", "runtime.data_dir_failed", "file.timeout", "timeout"),
        ("ValueError", "runtime.data_dir_failed", "startup.failed", "internal"),
        ("TypeError", "stdio.unexpected_error", "runtime.unexpected_error", "internal"),
    ],
)
def test_startup_error_is_logged_once(tmp_path: Path, failure: str, event: str, code: str, kind: str) -> None:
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
    assert record["error_code"] == code
    assert record["error_kind"] == kind
    assert record["message"]
    assert record["level"] == "ERROR"


def test_dispatch_failures_are_isolated(tmp_path: Path) -> None:
    setup = """
from app.stdio.router import Router

dispatch = Router.dispatch

async def fail_selected(self, request):
    method = request.method
    if method == "fail.request":
        raise OSError("private-request-marker")
    if method == "fail.notification":
        raise RuntimeError("private-notification-marker")
    return await dispatch(self, request)

Router.dispatch = fail_selected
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
    assert all(item["error_code"] == "stdio.request_failed" and item["error_kind"] == "internal" for item in records)


def test_oversized_line_logs_failure(tmp_path: Path) -> None:
    data = b"x" * (1024 * 1024 + 1)

    result = subprocess.run(_command(tmp_path), cwd=_ROOT, input=data, capture_output=True, timeout=10)

    assert result.returncode == 1
    assert result.stdout == b""
    record = json.loads(result.stderr)
    assert record["event"] == record["error_code"] == "stdio.line_too_large"
    assert record["error_kind"] == "resource_exhausted"
    assert record["error_type"] == "MessageTooLargeError"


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
    record = json.loads(result.stderr)
    assert record["event"] == record["error_code"] == "stdio.output_closed"
    assert record["error_kind"] == "unavailable"
    assert record["error_type"] == "BrokenPipeError"


def test_business_diagnostics_are_only_logged_locally(tmp_path: Path) -> None:
    setup = """
from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialError
from app.stdio.router import Router

original = Router.dispatch
async def dispatch(self, request):
    method = request.method
    if method == "private-method":
        raise CredentialError(
            CredentialCode.CONFLICT, detail="private-detail"
        ) from RuntimeError("private-cause")
    return await original(self, request)
Router.dispatch = dispatch
"""
    request = b'{"jsonrpc":"2.0","id":null,"method":"private-method","params":{"x":"private-request"}}\n'
    notice = b'{"jsonrpc":"2.0","method":"private-method"}\n'
    result = subprocess.run(
        _command(tmp_path, setup=setup), cwd=_ROOT, input=request + notice + _INFO, capture_output=True, timeout=10
    )
    assert result.returncode == 0
    assert b"private-" not in result.stdout + result.stderr
    failed, success = map(json.loads, result.stdout.splitlines())
    assert failed == {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": "Internal error"}}
    assert success["id"] == 1 and "result" in success
    records = [json.loads(line) for line in result.stderr.splitlines()]
    assert len(records) == 2
    for record in records:
        assert record["event"] == "stdio.request_failed"
        assert record["error_type"] == "CredentialError"
        assert record["error_code"] == "credential.conflict"
        assert record["error_kind"] == "conflict"
        assert record["message"] == "凭据已被修改或删除"


@pytest.mark.parametrize(
    ("operation", "redirect_fails"),
    [("read", False), ("write", False), ("write", True)],
    ids=["read", "write", "write-and-redirect"],
)
def test_io_error_diagnostic(tmp_path: Path, operation: str, redirect_fails: bool) -> None:
    setup = f"""
from app.stdio import server
from io import BytesIO

class Broken(BytesIO):
    def readline(self, size=-1):
        raise OSError("private-marker")

    def write(self, data):
        raise OSError("private-marker")

def fail_redirect(*args):
    raise PermissionError("private-redirect-marker")

from app.stdio.transport import StreamTransport
serve = server.serve
async def fail(transport, *, handler):
    if "{operation}" == "read":
        transport = StreamTransport(Broken(), BytesIO())
    else:
        transport = StreamTransport(BytesIO({_INFO!r}), Broken())
    if {redirect_fails}:
        import os
        os.dup2 = fail_redirect
    await serve(transport, handler=handler)

server.serve = fail
"""
    result = subprocess.run(_command(tmp_path, setup=setup), cwd=_ROOT, input=_INFO, capture_output=True, timeout=10)
    assert result.returncode == 1 and result.stdout == b""
    assert b"private-" not in result.stderr
    records = [json.loads(line) for line in result.stderr.splitlines()]
    if redirect_fails:
        warning, record = records
        assert warning["event"] == "stdio.redirect_failed"
        assert warning["level"] == "WARNING"
        assert warning["error_type"] == "PermissionError"
    else:
        [record] = records
    assert record["level"] == "ERROR"
    assert record["event"] == "stdio.io_failed"
    assert record["error_type"] == "OSError"
    assert record["error_code"] == f"stdio.{operation}_failed"
    assert record["error_kind"] == "unavailable"


def test_backlog_disconnect_discards_stdout_and_logs_only_safe_diagnostic(tmp_path: Path) -> None:
    setup = """
import os
from app.stdio import server
from app.stdio.codes import StdioCode
from app.stdio.errors import StdioError

redirect = os.dup2
def record_redirect(src, dst, *args, **kwargs):
    result = redirect(src, dst, *args, **kwargs)
    if dst == 1:
        (directory / "redirected").touch()
    return result

async def overloaded(transport, *, handler):
    os.dup2 = record_redirect
    raise StdioError(StdioCode.OUTPUT_BACKLOG, detail="private-marker")

server.serve = overloaded
"""
    result = subprocess.run(_command(tmp_path, setup=setup), cwd=_ROOT, input=b"", capture_output=True, timeout=15)
    assert result.returncode == 1 and result.stdout == b""
    assert (tmp_path / "redirected").exists()
    assert b"private-marker" not in result.stderr
    [record] = [json.loads(line) for line in result.stderr.splitlines()]
    assert record["level"] == "ERROR"
    assert record["event"] == record["error_code"] == "stdio.output_backlog"
    assert record["error_kind"] == "resource_exhausted"


def test_slow_application_cleanup_logs_once_before_normal_exit(tmp_path: Path) -> None:
    setup = """
import asyncio
from app.runtime import resources

resources.DEFAULT_CLEANUP_WARNING_SECONDS = 0
close_pool = build.httpx.AsyncHTTPTransport.__aexit__

async def delayed_close(pool, *args):
    await asyncio.sleep(0.01)
    await close_pool(pool, *args)
    (directory / "pool-closed").touch()

build.httpx.AsyncHTTPTransport.__aexit__ = delayed_close
"""
    result = subprocess.run(_command(tmp_path, setup=setup), cwd=_ROOT, input=_INFO, capture_output=True, timeout=15)
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"jsonrpc": "2.0", "id": 1, "result": {"name": "my-agent"}}
    assert (tmp_path / "pool-closed").exists()
    [record] = [json.loads(line) for line in result.stderr.splitlines()]
    assert record["level"] == "WARNING"
    assert record["event"] == "runtime.cleanup_slow.application"


def test_database_dispose_only_failure_logs_once(tmp_path: Path) -> None:
    setup = """
from sqlalchemy.ext.asyncio import AsyncEngine

dispose = AsyncEngine.dispose
async def fail_cleanup(engine):
    await dispose(engine)
    raise OSError("private-dispose")
AsyncEngine.dispose = fail_cleanup
"""
    result = subprocess.run(_command(tmp_path, setup=setup), cwd=_ROOT, input=b"", capture_output=True, timeout=10)
    assert result.returncode == 1 and result.stdout == b""
    assert b"private-" not in result.stderr
    [line] = result.stderr.splitlines()
    record = json.loads(line)
    assert record["event"] == "stdio.application_failed"
    assert record["error_type"] == "DatabaseOperationError"
    assert record["error_code"] == "database.dispose_failed"
    assert record["error_kind"] == "internal"


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="POSIX 标准流和退出信号")
@pytest.mark.parametrize("stop", ["cancel", "shutdown", "sigterm", "sigint"])
async def test_slow_rpc_cleanup_precedes_dependencies(tmp_path: Path, startup_command: list[str], stop: str) -> None:
    # 仅为测试注入慢方法。确认子任务的 finally 还能访问数据库，随后应用才释放连接池。
    setup = """
from app.stdio.router import Router
from app.stdio import server
from app.bootstrap import runner
from app.stdio.scheduler import Limits

original_entry = runner._run_entry
async def track(settings, entry, environment):
    async def wrapped(app):
        global application
        application = app
        return await entry(app)
    return await original_entry(settings, wrapped, environment)

runner._run_entry = track
original = Router.dispatch
async def delayed(self, request):
    if request.method != "test.wait":
        return await original(self, request)
    try:
        await asyncio.Event().wait()
    finally:
        await application.providers.list_providers()
        assert not (directory / "disposed").exists()
        (directory / "handler-closed").touch()

Router.dispatch = delayed
serve = server.serve
async def short_grace(transport, *, handler):
    await serve(transport, handler=handler, limits=Limits(drain_timeout=0.05))

server.serve = short_grace
"""
    command = startup_command.copy()
    command[3] = command[3].replace('runpy.run_path("main.py"', setup + '\nrunpy.run_path("main.py"')
    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=_ROOT,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(15):
            assert process.stdin and process.stdout and process.stderr
            process.stdin.write(b'{"jsonrpc":"2.0","method":"test.wait","id":"slow"}\n' + _INFO)
            await process.stdin.drain()
            assert json.loads(await process.stdout.readline())["id"] == 1
            if stop.startswith("sig"):
                process.send_signal(signal.SIGINT if stop == "sigint" else signal.SIGTERM)
            else:
                if stop == "cancel":
                    process.stdin.write(b'{"jsonrpc":"2.0","method":"request.cancel","params":{"id":"slow"}}\n')
                process.stdin.write(b'{"jsonrpc":"2.0","method":"system.shutdown","id":9}\n' + _INFO)
                await process.stdin.drain()
                cancelled = json.loads(await process.stdout.readline())
                assert cancelled["id"] == "slow" and cancelled["error"]["code"] == -32002
                assert json.loads(await process.stdout.readline()) == {"jsonrpc": "2.0", "id": 9, "result": {}}

            # 不关闭 stdin，子进程必须独立退出。
            await process.wait()
            assert await process.stderr.read() == b""
            assert await process.stdout.read() == b""
            assert process.returncode == {"sigint": 130, "sigterm": 143}.get(stop, 0)
            assert await asyncio.to_thread((tmp_path / "handler-closed").exists)
            assert await asyncio.to_thread((tmp_path / "disposed").read_bytes) == b"1"
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


@pytest.mark.skipif(os.name != "posix", reason="仅向独立 POSIX 子进程发送退出信号")
@pytest.mark.parametrize(("signum", "exit_code"), [(signal.SIGTERM, 143), (signal.SIGINT, 130)])
@pytest.mark.parametrize("stage", ["http", "database"])
def test_signal_during_dependency_cleanup(
    tmp_path: Path,
    signum: int,
    exit_code: int,
    stage: str,
) -> None:
    # stdin 已正常结束。让第一次退出信号精确落在连接池的异步清理中。
    setup = f"""
import asyncio
import os
from sqlalchemy.ext.asyncio import AsyncEngine

close_pool = build.httpx.AsyncHTTPTransport.__aexit__
dispose = AsyncEngine.dispose

async def interrupt_at(stage):
    if stage == {stage!r}:
        os.kill(os.getpid(), {int(signum)})
        await asyncio.sleep(0.01)

async def track_close(pool, *args):
    await interrupt_at("http")
    await close_pool(pool, *args)
    (directory / "pool-closed").touch()

async def track_dispose(engine):
    await interrupt_at("database")
    await dispose(engine)
    (directory / "disposed").touch()

build.httpx.AsyncHTTPTransport.__aexit__ = track_close
AsyncEngine.dispose = track_dispose
"""
    result = subprocess.run(_command(tmp_path, setup=setup), cwd=_ROOT, input=b"", capture_output=True, timeout=15)
    assert result.returncode == exit_code
    assert result.stdout == result.stderr == b""
    assert (tmp_path / "pool-closed").exists()
    assert (tmp_path / "disposed").exists()
