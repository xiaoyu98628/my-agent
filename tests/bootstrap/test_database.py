"""验证数据库装配的就绪时机、异常边界、任务取消和资源释放。"""

import asyncio
from datetime import UTC
from pathlib import Path
from unittest.mock import patch
from uuid import uuid7

import pytest
from sqlalchemy import MetaData, select, text

from app.bootstrap import build, model_registry
from app.config.database import DatabaseSettings, SQLiteSettings
from app.files.persistence.models import FileStoreMetadata
from app.storage.codes import DatabaseCode
from app.storage.database import Database
from app.storage.errors import (
    DatabaseError,
    DatabaseMigrationError,
    DatabaseOperationError,
    DatabaseSchemaError,
    DatabaseSetupError,
)
from tests.storage.schema_checks import check_schema_version

pytestmark = pytest.mark.asyncio


async def _assert_closed(database: Database) -> None:
    with pytest.raises(DatabaseError) as failed:
        async with database.transaction():
            pytest.fail("退出应用上下文后不应再允许开启事务")
    assert failed.value.error is DatabaseCode.CLOSED


async def test_ready_database_is_usable_and_runtime_errors_propagate(startup_settings: DatabaseSettings) -> None:
    async with asyncio.timeout(10):
        with pytest.raises(DatabaseOperationError):
            async with build.open_application_database(startup_settings) as database:
                await check_schema_version(database)
                async with database.transaction() as session:
                    await session.execute(text("SELECT * FROM missing_business_table"))

        await _assert_closed(database)
        async with build.open_application_database(startup_settings) as reopened:
            await check_schema_version(reopened)
        await _assert_closed(reopened)


async def test_up_to_date_database_still_requires_registered_models(startup_settings: DatabaseSettings) -> None:
    async with build.open_application_database(startup_settings) as database:
        await check_schema_version(database)

    # 第二次启动无需执行迁移，应用仍应在交出数据库前校验模型清单。
    with patch.object(model_registry, "_ORM_MODELS", ()), pytest.raises(RuntimeError, match="模型清单不能为空"):
        async with build.open_application_database(startup_settings):
            pytest.fail("模型清单为空时不应交出数据库")


async def test_database_reopen_preserves_file_store_initialization(startup_settings: DatabaseSettings) -> None:
    identity = uuid7()
    async with build.open_application_database(startup_settings) as database:
        async with database.transaction() as session:
            row = (await session.scalars(select(FileStoreMetadata))).one()
            assert (row.slot, row.state, row.revision) == (1, "unbound", 1)
            assert row.store_id is row.format_version is None
            assert row.created_at == row.updated_at and row.created_at.tzinfo is UTC
            created_at = row.created_at
            # 模拟已提交身份、物理目录尚未初始化时进程退出。
            row.store_id = identity
            row.state = "initializing"
            row.format_version = 1
            row.revision = 2

    async with build.open_application_database(startup_settings) as reopened:
        async with reopened.transaction() as session:
            saved = (await session.scalars(select(FileStoreMetadata))).one()
            assert (saved.slot, saved.store_id, saved.format_version) == (1, identity, 1)
            assert (saved.state, saved.revision, saved.created_at) == ("initializing", 2, created_at)
            saved.state = "ready"
            saved.revision = 3

    async with build.open_application_database(startup_settings) as reopened:
        async with reopened.transaction() as session:
            ready = (await session.scalars(select(FileStoreMetadata))).one()
            assert (ready.store_id, ready.state, ready.revision) == (identity, "ready", 3)


async def test_open_failure_skips_migration(startup_settings: DatabaseSettings, tmp_path: Path) -> None:
    if startup_settings.postgresql is None:
        # 已有普通文件占用父目录名，确保在创建引擎时失败。
        await asyncio.to_thread((tmp_path / "blocked").touch)
        sqlite = SQLiteSettings(path=Path("blocked/agent.db"))
        settings = startup_settings.model_copy(update={"sqlite": sqlite})
        expected = DatabaseSetupError
    else:
        target = startup_settings.postgresql
        missing = target.model_copy(update={"schema_name": f"{target.schema_name}_missing"})
        settings = startup_settings.model_copy(update={"postgresql": missing})
        expected = DatabaseSchemaError

    with patch.object(build, "ensure_database_schema") as migrate, pytest.raises(build.StartupError) as caught:
        async with build.open_application_database(settings):
            pytest.fail("连接失败时不应交出数据库")
    assert caught.value.stage == "database_open"
    assert isinstance(caught.value.__cause__, expected)
    expected_code = (
        DatabaseCode.SETUP_FAILED if startup_settings.postgresql is None else DatabaseCode.SCHEMA_UNAVAILABLE
    )
    assert caught.value.__cause__.error is expected_code
    migrate.assert_not_called()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (DatabaseMigrationError(DatabaseCode.MIGRATION_FAILED, detail="private-migration-marker"), build.StartupError),
        (TypeError("private-migration-marker"), TypeError),
    ],
    ids=["migration", "unexpected"],
)
async def test_schema_failure_closes_database_and_preserves_cause(
    startup_settings: DatabaseSettings, error: Exception, expected: type[Exception]
) -> None:
    with patch.object(build, "ensure_database_schema", side_effect=error) as migrate, pytest.raises(expected) as caught:
        async with build.open_application_database(startup_settings):
            pytest.fail("迁移失败时不应交出数据库")
    if isinstance(caught.value, build.StartupError):
        assert caught.value.stage == "database_schema"
        assert caught.value.__cause__ is error
        assert "private-migration-marker" not in str(caught.value)
    else:
        assert caught.value is error
    migrate.assert_awaited_once()
    assert migrate.await_args is not None
    await _assert_closed(migrate.await_args.args[0])


async def test_cancelling_startup_releases_database(startup_settings: DatabaseSettings) -> None:
    started = asyncio.Event()
    opened: list[Database] = []

    async def pause(database: Database, *, metadata: MetaData) -> None:
        assert metadata.tables
        opened.append(database)
        started.set()
        await asyncio.Event().wait()

    async def start() -> None:
        async with build.open_application_database(startup_settings):
            pytest.fail("被取消的启动不应交出数据库")

    with patch.object(build, "ensure_database_schema", pause):
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            task = tasks.create_task(start())
            await started.wait()
            task.cancel()
    assert task.cancelled()
    await _assert_closed(opened[0])


@pytest.mark.parametrize(
    "ddl",
    [
        # 会话通过外键引用工作区，改名即可模拟表缺失，不需要级联删除依赖。
        "ALTER TABLE workspaces RENAME TO old_workspaces",
        "ALTER TABLE workspaces RENAME COLUMN name TO old_name",
        "DROP TABLE file_store_metadata",
        "ALTER TABLE file_objects RENAME COLUMN sha256 TO old_sha256",
        "ALTER TABLE files RENAME COLUMN object_id TO old_object_id",
    ],
    ids=["table", "column", "file-store", "file-object-digest", "file-object-reference"],
)
async def test_current_revision_requires_application_columns(startup_settings: DatabaseSettings, ddl: str) -> None:
    # 只在独立的临时库或随机 schema 中模拟版本号没变、表结构已损坏的情况。
    async with build.open_application_database(startup_settings) as database:
        async with database.transaction() as session:
            await session.execute(text(ddl))
        await check_schema_version(database)

    with pytest.raises(build.StartupError) as caught:
        async with build.open_application_database(startup_settings):
            pytest.fail("启动检查没有发现必要表或列缺失")
    assert caught.value.stage == "database_schema"
    cause = caught.value.__cause__
    assert isinstance(cause, DatabaseSchemaError)
    assert cause.error is DatabaseCode.INCOMPLETE_SCHEMA


async def test_extra_column_survives_startup(startup_settings: DatabaseSettings) -> None:
    async with build.open_application_database(startup_settings) as database:
        async with database.transaction() as session:
            await session.execute(text("ALTER TABLE workspaces ADD COLUMN extra_note TEXT"))

    async with build.open_application_database(startup_settings) as reopened:
        async with reopened.transaction() as session:
            await session.execute(text("SELECT extra_note FROM workspaces"))
