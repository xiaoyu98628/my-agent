"""验证同版本编辑及独立 SQLite 实例之间的分组写入竞争。"""

import asyncio
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import update

from app.bootstrap.build import open_application_database
from app.config.database import DatabaseSettings
from app.storage.database import open_database
from app.workspace.codes import WorkspaceCode
from app.workspace.errors import WorkspaceError
from app.workspace.persistence.models import WorkspaceGroup
from app.workspace.service import WorkspaceService
from app.workspace.types import WorkspaceInfo, WorkspaceInput

pytestmark = pytest.mark.asyncio


async def test_concurrent_edit_uses_one_version(
    startup_settings: DatabaseSettings, monkeypatch: pytest.MonkeyPatch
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
            results = await asyncio.gather(
                *(
                    service.update(saved.id, config=WorkspaceInput(name=name), expected_updated_at=saved.updated_at)
                    for name in ("a", "b")
                ),
                return_exceptions=True,
            )

        assert (
            sum(isinstance(result, WorkspaceError) and result.error is WorkspaceCode.CONFLICT for result in results)
            == 1
        )
        current = await get(saved.id)
        assert current in results
        assert current.config.name in ("a", "b")
        assert current.updated_at > saved.updated_at


async def test_sqlite_delete_waits_for_pending_group_rename(tmp_path: Path) -> None:
    settings = DatabaseSettings(data_dir=tmp_path)
    async with open_application_database(settings) as first, open_database(settings) as second:
        service = WorkspaceService(second)
        group = await service.create_group("旧名称")
        project = await service.create(WorkspaceInput(name="项目", group_id=group.id))
        version = group.updated_at + timedelta(microseconds=1)

        async def delete_stale_group() -> None:
            with pytest.raises(WorkspaceError) as failed:
                await service.delete_group(group.id, expected_updated_at=group.updated_at)
            assert failed.value.error is WorkspaceCode.CONFLICT

        # 两个独立连接池模拟两个应用实例。重命名尚未提交，删除应等待后再检查版本。
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            async with first.transaction() as session:
                await session.execute(
                    update(WorkspaceGroup)
                    .where(WorkspaceGroup.id == group.id)
                    .values(name="新名称", updated_at=version)
                )
                pending = tasks.create_task(delete_stale_group())
                await asyncio.wait([pending], timeout=0.1)

        (remaining,) = await service.list_groups()
        assert remaining.name == "新名称" and remaining.updated_at == version
        assert await service.get(project.id) == project
