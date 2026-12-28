"""验证 SQLite 和 PostgreSQL 上的应用装配、凭据依赖隔离、进程入口与退出清理。"""

import asyncio
import logging
import threading
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Never
from unittest.mock import Mock
from uuid import UUID, uuid7

import httpx
import pytest
from pydantic import SecretStr

from app.bootstrap import build, runner
from app.bootstrap.application import Application
from app.config.database import DatabaseSettings
from app.config.settings import Settings
from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialEnvUnavailableError, CredentialKeyNotFoundError, CredentialValidationError
from app.credentials.key_store import SystemKeyStore
from app.credentials.types import EnvReference
from app.model_provider.codes import ModelCode, ProviderCode
from app.model_provider.errors import ModelValidationError, ProviderValidationError
from app.runtime.codes import RuntimeCode
from app.storage.codes import DatabaseCode
from app.storage.database import Database
from app.storage.errors import DatabaseError
from app.workspace.codes import WorkspaceCode
from app.workspace.errors import WorkspaceValidationError
from app.workspace.types import WorkspaceInput
from tests.credentials.memory_keyring import MemoryKeyring

_CONFIG = '[app]\nname = "local"\n'


@pytest.fixture
def settings(tmp_path: Path, startup_settings: DatabaseSettings) -> Settings:
    # 本机配置与数据库位置分开，避免误用数据库目录保存主密钥索引。
    profile = tmp_path / "profile"
    profile.mkdir()
    path = profile / "config.toml"
    path.write_text(_CONFIG, encoding="utf-8")
    return Settings(config_file=path, database=startup_settings)


@pytest.fixture(autouse=True)
def keyring_factory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Mock:
    # 保留真实的密钥管理和加解密逻辑，所有用例只能访问内存密钥库。
    factory = Mock(return_value=MemoryKeyring())

    def make_store(data_dir: Path) -> SystemKeyStore:
        assert data_dir == tmp_path / "profile"
        return SystemKeyStore(data_dir, backend_factory=factory)

    monkeypatch.setattr(build, "SystemKeyStore", make_store)
    return factory


@pytest.mark.asyncio
async def test_change_environment_reference_without_reconfiguring(settings: Settings, keyring_factory: Mock) -> None:
    environment = {"DEMO_A": "fake-a"}
    async with build.open_application(settings, environment=environment) as app:
        assert isinstance(app, Application)
        assert app.name == "local"
        original = await app.credentials.create(kind="api_key", source=EnvReference("DEMO_A"))
        assert await app.credentials.resolve(original.id, expected_kind="api_key") == SecretStr("fake-a")

        changed = await app.credentials.replace_source(
            original.id, expected_revision=original.revision, source=EnvReference("DEMO_B")
        )
        with pytest.raises(CredentialEnvUnavailableError):
            await app.credentials.resolve(changed.id, expected_kind="api_key")
        environment["DEMO_B"] = "fake-b"
        assert await app.credentials.resolve(changed.id, expected_kind="api_key") == SecretStr("fake-b")

    keyring_factory.assert_not_called()
    assert not await asyncio.to_thread((settings.config_file.parent / "credential-key-id").exists)
    assert await asyncio.to_thread(settings.config_file.read_text, encoding="utf-8") == _CONFIG
    with pytest.raises(DatabaseError) as failed:
        await app.credentials.get_info(original.id)
    assert failed.value.error is DatabaseCode.CLOSED


@pytest.mark.asyncio
async def test_applications_sharing_database_keep_separate_environments(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEMO_A", "outside")
    async with build.open_application(settings, environment={"DEMO_A": "local"}) as first:
        ref = await first.credentials.create(kind="api_key", source=EnvReference("DEMO_A"))
        async with build.open_application(settings, environment={}) as second:
            assert await second.credentials.get_info(ref.id) == ref
            with pytest.raises(CredentialEnvUnavailableError):
                await second.credentials.resolve(ref.id, expected_kind=ref.kind)
        assert await first.credentials.resolve(ref.id, expected_kind=ref.kind) == SecretStr("local")


@pytest.mark.asyncio
async def test_encrypted_credential_survives_reopen_and_requires_original_key(
    settings: Settings, keyring_factory: Mock
) -> None:
    index = settings.config_file.parent / "credential-key-id"
    secret = SecretStr("local-test-secret")
    async with build.open_application(settings, environment={}) as app:
        keyring_factory.assert_not_called()
        assert not await asyncio.to_thread(index.exists)
        ref = await app.credentials.create(kind="api_key", source=secret)
        assert await asyncio.to_thread(index.read_text, encoding="ascii") == ref.key_id

    async with build.open_application(settings, environment={}) as reopened:
        assert await reopened.credentials.resolve(ref.id, expected_kind=ref.kind) == secret
        assert keyring_factory.return_value.writes == 1

    # 模拟可访问同一数据库，但系统密钥库中没有对应主密钥的情况。
    empty = MemoryKeyring()
    keyring_factory.return_value = empty
    async with build.open_application(settings, environment={}) as fresh:
        with pytest.raises(CredentialKeyNotFoundError):
            await fresh.credentials.resolve(ref.id, expected_kind=ref.kind)
    assert empty.writes == 0
    assert await asyncio.to_thread(index.read_text, encoding="ascii") == ref.key_id


@pytest.mark.asyncio
async def test_assembly_failure_closes_database_and_preserves_error(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = RuntimeError("assembly failed")
    opened: list[Database] = []

    def fail(database: Database, *args: object, **kwargs: object) -> Never:
        opened.append(database)
        raise error

    monkeypatch.setattr(build, "CredentialService", fail)
    with pytest.raises(RuntimeError) as caught:
        async with build.open_application(settings, environment={}):
            pytest.fail("装配失败时不应交出应用")
    assert caught.value is error
    [database] = opened
    with pytest.raises(DatabaseError) as failed:
        async with database.transaction():
            pytest.fail("装配失败后数据库应已关闭")
    assert failed.value.error is DatabaseCode.CLOSED


@pytest.mark.asyncio
async def test_cancel_during_pool_construction_closes_completed_pool(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """工作线程一旦开始创建连接池，启动取消后仍要接管并关闭返回的资源。"""
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    built = threading.Event()
    closes = []

    class Pool(httpx.AsyncBaseTransport):
        async def aclose(self) -> None:
            closes.append(self)

    pool = Pool()

    def construct(*, trust_env: bool) -> Pool:
        loop.call_soon_threadsafe(started.set)
        if not release.wait(5):
            raise TimeoutError("连接池构造未获放行")
        built.set()
        return pool

    async def start() -> None:
        async with build.open_application(settings, environment={}):
            pytest.fail("已取消的启动不能交出应用")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", construct)
    async with asyncio.timeout(10):
        owner = asyncio.create_task(start())
        try:
            await started.wait()
            owner.cancel()
            await asyncio.sleep(0)
        finally:
            release.set()
            (outcome,) = await asyncio.gather(owner, return_exceptions=True)
        assert isinstance(outcome, asyncio.CancelledError)
        assert await asyncio.to_thread(built.wait, 2)
        assert closes == [pool]


@pytest.mark.asyncio
@pytest.mark.parametrize("uid", [None, "01900000-0000-7000-8000-000000000001"])
async def test_services_keep_domain_validation_before_io(settings: Settings, uid: UUID) -> None:
    """协议可解析字符串 UUID，直接调用服务时仍必须携带 UUID 对象。"""
    async with build.open_application(settings, environment={}) as app:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(Database, "transaction", Mock(side_effect=AssertionError("非法参数不应开始事务")))
            with pytest.raises(WorkspaceValidationError) as workspace:
                await app.workspaces.get(uid)
            with pytest.raises(CredentialValidationError) as credential:
                await app.credentials.get_info(uid)
            with pytest.raises(ProviderValidationError) as provider:
                await app.providers.get(uid)
            with pytest.raises(ModelValidationError) as model:
                await app.models.get(uid)

    assert workspace.value.error is WorkspaceCode.INVALID
    assert credential.value.error is CredentialCode.ID_INVALID
    assert provider.value.error is ProviderCode.INVALID
    assert model.value.error is ModelCode.INVALID


@pytest.mark.asyncio
async def test_cancel_while_entering_pool_closes_it_once(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """已构造的连接池尚未完成进入，此时取消仍要释放它。"""
    entering = asyncio.Event()
    calls: list[str] = []

    class Pool(httpx.AsyncBaseTransport):
        async def __aenter__(self) -> Pool:
            entering.set()
            await asyncio.Event().wait()
            return self

        async def aclose(self) -> None:
            calls.append("close")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *, trust_env: Pool())

    async def start() -> None:
        async with build.open_application(settings, environment={}):
            pytest.fail("取消后不应交出应用")

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        owner = group.create_task(start())
        await entering.wait()
        owner.cancel()

    assert owner.cancelled()
    assert calls == ["close"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True], ids=["normal", "business"])
async def test_pool_close_waits_through_late_cancellation(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, failed: bool
) -> None:
    """直接使用应用上下文时，清理不应依赖进程入口额外提供的保护。"""
    closing, release = asyncio.Event(), asyncio.Event()
    calls: list[str] = []
    primary = ValueError("business")

    class Pool(httpx.AsyncBaseTransport):
        async def aclose(self) -> None:
            calls.append("start")
            closing.set()
            await release.wait()
            calls.append("done")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *, trust_env: Pool())

    async def run() -> None:
        async with build.open_application(settings, environment={}):
            if failed:
                raise primary

    async with asyncio.timeout(5):
        owner = asyncio.create_task(run())
        try:
            await closing.wait()
            owner.cancel("late")
            await asyncio.sleep(0)
        finally:
            release.set()
            (outcome,) = await asyncio.gather(owner, return_exceptions=True)

    assert calls == ["start", "done"]
    if failed:
        assert outcome is primary
    else:
        assert isinstance(outcome, asyncio.CancelledError)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["normal", "error", "cancel", "generator-close"])
async def test_pool_close_failure_preserves_exit_reason(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    close_error = httpx.CloseError("private-cleanup")
    primary = RuntimeError("业务操作失败")
    close_count = 0
    opened: list[Application] = []

    class FailingPool(httpx.AsyncBaseTransport):
        async def aclose(self) -> None:
            nonlocal close_count
            close_count += 1
            raise close_error

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *, trust_env: FailingPool())

    async def applications() -> AsyncGenerator[Application]:
        async with build.open_application(settings, environment={}) as app:
            yield app

    async def run() -> None:
        if case == "generator-close":
            # 外层生成器主动结束，调用方仍需知道 HTTP 连接池关闭失败。
            source = applications()
            opened.append(await anext(source))
            await source.aclose()
            return

        async with build.open_application(settings, environment={}) as app:
            opened.append(app)
            if case == "error":
                raise primary
            if case == "cancel":
                # 将取消隔离在子任务中，真实经过上下文管理器的退出路径。
                task = asyncio.current_task()
                assert task is not None
                task.cancel()
                await asyncio.sleep(0)

    worker = asyncio.create_task(run())
    if case in ("normal", "generator-close"):
        with pytest.raises(httpx.CloseError) as failed_close:
            await worker
        assert failed_close.value is close_error
    elif case == "error":
        with pytest.raises(RuntimeError) as failed:
            await worker
        assert failed.value is primary
        assert primary.__context__ is None
        assert any("HTTP" in note and "CloseError" in note for note in primary.__notes__)
        assert "private-cleanup" not in str(primary.__notes__)
    else:
        with pytest.raises(asyncio.CancelledError):
            await worker
        assert worker.cancelled()

    assert close_count == 1
    [app] = opened
    with pytest.raises(DatabaseError) as closed:
        await app.credentials.get_info(uuid7())
    assert closed.value.error is DatabaseCode.CLOSED


@pytest.mark.asyncio
async def test_cancelling_active_application_closes_database(settings: Settings) -> None:
    ready: asyncio.Future[Application] = asyncio.get_running_loop().create_future()

    async def serve() -> None:
        async with build.open_application(settings, environment={}) as app:
            ready.set_result(app)
            await asyncio.Event().wait()

    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        task = tasks.create_task(serve())
        app = await ready
        task.cancel()
    assert task.cancelled()
    with pytest.raises(DatabaseError) as failed:
        await app.credentials.get_info(uuid7())
    assert failed.value.error is DatabaseCode.CLOSED


@pytest.fixture
def isolated_process(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """在 pytest 进程内运行入口，避免替换进程共享的日志处理器和读取用户配置。"""
    monkeypatch.setattr(runner, "configure_logging", lambda stream: logging.Logger("isolated"))
    monkeypatch.setattr(runner, "load_startup_settings", lambda: settings)


@pytest.mark.usefixtures("isolated_process")
@pytest.mark.parametrize(("mode", "expected_code"), [("immediate", 7), ("success", 9), ("error", 1)])
def test_process_entry_lifetime_and_exit_code(mode: str, expected_code: int, caplog: pytest.LogCaptureFixture) -> None:
    seen: list[Application] = []

    async def entry(app: Application) -> int:
        seen.append(app)
        if mode == "immediate":
            return 7

        ref = await app.credentials.create(kind="api_key", source=EnvReference("DEMO_C"))
        assert await app.credentials.resolve(ref.id, expected_kind=ref.kind) == SecretStr("fake-c")
        if mode == "error":
            raise LookupError("private-entry-marker")
        return 9

    code = runner.run_process("example", entry, environment={"DEMO_C": "fake-c"})
    assert code == expected_code
    [app] = seen
    assert app.name == "local"
    if mode == "error":
        [record] = [item for item in caplog.records if item.name == "app.example"]
        assert record.getMessage() == "example.unexpected_error"
        assert getattr(record, "error_type", None) == "LookupError"
        assert getattr(record, "diagnostic", None) is RuntimeCode.UNEXPECTED
        assert "private-entry-marker" not in caplog.text
    with pytest.raises(DatabaseError) as failed:
        asyncio.run(app.credentials.get_info(uuid7()))
    assert failed.value.error is DatabaseCode.CLOSED


@pytest.mark.usefixtures("isolated_process")
def test_async_entry_preserves_app_error_and_closes_database(caplog: pytest.LogCaptureFixture) -> None:
    seen: list[Application] = []

    async def entry(app: Application) -> int:
        seen.append(app)
        await app.credentials.get_info(uuid7())
        pytest.fail("查询不存在的凭据应当失败")

    assert runner.run_process("example", entry, environment={}) == 1
    [record] = [item for item in caplog.records if item.name == "app.example"]
    assert record.levelno == logging.ERROR
    assert record.getMessage() == "example.application_failed"
    assert getattr(record, "error_type", None) == "CredentialError"
    assert getattr(record, "diagnostic", None) is CredentialCode.NOT_FOUND
    assert record.exc_info is None

    [app] = seen
    with pytest.raises(DatabaseError) as failed:
        asyncio.run(app.credentials.get_info(uuid7()))
    assert failed.value.error is DatabaseCode.CLOSED


@pytest.mark.usefixtures("isolated_process")
@pytest.mark.parametrize("signal", [asyncio.CancelledError(), SystemExit(7)], ids=["cancel", "exit"])
def test_process_propagates_control_flow_after_cleanup(signal: BaseException, caplog: pytest.LogCaptureFixture) -> None:
    seen: list[Application] = []

    async def entry(app: Application) -> int:
        seen.append(app)
        raise signal

    with pytest.raises(type(signal)) as caught:
        runner.run_process("example", entry, environment={})

    assert caught.value is signal
    assert not any(item.name == "app.example" for item in caplog.records)
    [app] = seen
    with pytest.raises(DatabaseError) as failed:
        asyncio.run(app.credentials.get_info(uuid7()))
    assert failed.value.error is DatabaseCode.CLOSED


@pytest.mark.asyncio
async def test_workspaces_across_restarts(settings: Settings) -> None:
    async with build.open_application(settings, environment={}) as app:
        saved = await app.workspaces.create(WorkspaceInput(name="日常助手"))
    async with build.open_application(settings, environment={}) as reopened:
        assert await reopened.workspaces.get(saved.id) == saved
