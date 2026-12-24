"""验证同版本写入、目录检查期间的并发修改和分组写入竞争。"""

import asyncio
from pathlib import Path
from threading import Event
from uuid import UUID

import pytest
from sqlalchemy import update

from app.bootstrap.build import open_application_database
from app.config.database import DatabaseSettings
from app.storage.database import open_database
from app.workspace import service as workspace_service
from app.workspace.codes import WorkspaceCode
from app.workspace.errors import WorkspaceError
from app.workspace.persistence.models import WorkspaceGroup
from app.workspace.service import WorkspaceService
from app.workspace.types import WorkspaceInfo, WorkspaceInput

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("change_state", [False, True], ids=["edit-edit", "edit-delete"])
async def test_concurrent_edit_uses_one_version(
    startup_settings: DatabaseSettings, monkeypatch: pytest.MonkeyPatch, change_state: bool
) -> None:
    async with open_application_database(startup_settings) as database:
        service = WorkspaceService(database)
        saved = await service.create(WorkspaceInput(name="原名"))
        get = service.get
        readers = asyncio.Barrier(2)

        async def read_snapshot(workspace_id: UUID) -> WorkspaceInfo:
            snapshot = await get(workspace_id)
            # 两个调用都完成读取再继续，确保冲突由写入时的 SQL 条件识别。
            await readers.wait()
            return snapshot

        monkeypatch.setattr(service, "get", read_snapshot)
        async with asyncio.timeout(10):
            if change_state:
                competing = service.change_state(saved.id, action="delete", expected_revision=saved.revision)
            else:
                competing = service.update(saved.id, config=WorkspaceInput(name="b"), expected_revision=saved.revision)

            results = await asyncio.gather(
                service.update(saved.id, config=WorkspaceInput(name="a"), expected_revision=saved.revision),
                competing,
                return_exceptions=True,
            )

        assert (
            sum(isinstance(result, WorkspaceError) and result.error is WorkspaceCode.CONFLICT for result in results)
            == 1
        )
        current = await get(saved.id)
        assert current in results
        if change_state:
            # 只有胜出的操作生效，不能把两个调用的结果合并。
            assert (current.config.name, current.deleted_at is not None) in {("原名", True), ("a", False)}
        else:
            assert current.config.name in ("a", "b")
            assert current.deleted_at is None
        assert current.revision == saved.revision + 1


async def test_group_deletion_during_directory_check_invalidates_editor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = DatabaseSettings(data_dir=tmp_path)
    async with open_application_database(settings) as database:
        service = WorkspaceService(database)
        group = await service.create_group("分组")
        saved = await service.create(WorkspaceInput(name="原名", group_id=group.id))
        config = WorkspaceInput(name="编辑", group_id=group.id, root_path=str(tmp_path))
        loop = asyncio.get_running_loop()
        checking = asyncio.Event()
        resume = Event()
        normalize = workspace_service.normalize_directories

        def pause_check(value: WorkspaceInput) -> WorkspaceInput:
            loop.call_soon_threadsafe(checking.set)
            if not resume.wait(timeout=10):
                raise TimeoutError("等待解除分组关联超时")
            return normalize(value)

        async def edit() -> None:
            with pytest.raises(WorkspaceError) as stale:
                await service.update(saved.id, config=config, expected_revision=saved.revision)
            assert stale.value.error is WorkspaceCode.CONFLICT

        # 只暂停文件系统检查，读取、解除关联和最终条件更新均使用真实数据库。
        monkeypatch.setattr(workspace_service, "normalize_directories", pause_check)
        async with asyncio.timeout(8), asyncio.TaskGroup() as tasks:
            tasks.create_task(edit())
            try:
                await checking.wait()
                await service.delete_group(group.id, expected_revision=group.revision)
            finally:
                resume.set()

        current = await service.get(saved.id)
        assert current.revision == saved.revision + 1
        assert current.config == WorkspaceInput(name="原名")
        assert await service.list_groups() == ()


async def test_sqlite_delete_waits_for_pending_group_rename(tmp_path: Path) -> None:
    settings = DatabaseSettings(data_dir=tmp_path)
    async with open_application_database(settings) as first, open_database(settings) as second:
        service = WorkspaceService(second)
        group = await service.create_group("旧名称")
        project = await service.create(WorkspaceInput(name="项目", group_id=group.id))
        version = group.revision + 1

        async def delete_stale_group() -> None:
            with pytest.raises(WorkspaceError) as failed:
                await service.delete_group(group.id, expected_revision=group.revision)
            assert failed.value.error is WorkspaceCode.CONFLICT

        # 两个独立连接池模拟两个应用实例。重命名尚未提交，删除应等待后再检查版本。
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            async with first.transaction() as session:
                await session.execute(
                    update(WorkspaceGroup).where(WorkspaceGroup.id == group.id).values(name="新名称", revision=version)
                )
                pending = tasks.create_task(delete_stale_group())
                done, _ = await asyncio.wait([pending], timeout=0.1)
                assert not done, "重命名事务提交前，删除操作应等待写锁"

        (remaining,) = await service.list_groups()
        assert remaining.name == "新名称" and remaining.revision == version
        assert await service.get(project.id) == project
