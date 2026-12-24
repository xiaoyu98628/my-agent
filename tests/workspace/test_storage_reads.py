"""验证坏 JSON 在详情、当前页和下一页的错误边界。"""

from pathlib import Path

import pytest
from sqlalchemy import text, update

from app.bootstrap.build import open_application_database
from app.config.database import DatabaseSettings
from app.storage.codes import DatabaseCode
from app.storage.database import Database
from app.storage.errors import DatabaseOperationError
from app.workspace.persistence.models import Workspace
from app.workspace.service import WorkspaceService
from app.workspace.types import WorkspaceInput

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("raw", ['["private-path"', b"\xff"], ids=["malformed", "invalid-utf8"])
async def test_invalid_json_does_not_poison_previous_page(tmp_path: Path, raw: str | bytes) -> None:
    # PostgreSQL 的 JSON 类型会在写入时阻止语法错误，使用隔离 SQLite 复现损坏。
    async with open_application_database(DatabaseSettings(data_dir=tmp_path)) as database:
        service = WorkspaceService(database)
        first = await service.create(WorkspaceInput(name="正常"))
        broken = await service.create(WorkspaceInput(name="损坏"))

        async with database.transaction() as session:
            await session.execute(
                text("UPDATE workspaces SET additional_paths = :raw WHERE name = :name"),
                {"raw": raw, "name": "损坏"},
            )

        page = await service.list_workspaces(limit=1)
        assert page.items == (first,) and page.next_offset == 1

        with pytest.raises(DatabaseOperationError) as detail:
            await service.get(broken.id)
        with pytest.raises(DatabaseOperationError) as listing:
            await service.list_workspaces(offset=page.next_offset, limit=1)

        for failure in (detail, listing):
            assert failure.value.error is DatabaseCode.OPERATION_FAILED
            assert "private-path" not in str(failure.value)
        assert await service.get(first.id) == first


@pytest.mark.parametrize("listing", [False, True], ids=["detail", "page"])
async def test_oversized_json_integer_is_a_storage_error(database: Database, listing: bool) -> None:
    service = WorkspaceService(database)
    saved = await service.create(WorkspaceInput(name="项目"))
    # 目录数组中的数字无效。超出 Python 默认整数转换上限时，解码器会先抛出 ValueError。
    raw = "[" + "9" * 5000 + "]"
    async with database.transaction() as session:
        await session.execute(text("UPDATE workspaces SET additional_paths = :raw"), {"raw": raw})

    with pytest.raises(DatabaseOperationError) as caught:
        if listing:
            await service.list_workspaces()
        else:
            await service.get(saved.id)
    assert caught.value.error is DatabaseCode.OPERATION_FAILED
    assert "99999999" not in str(caught.value)


async def test_invalid_directory_shape_is_rejected_on_its_own_page(database: Database) -> None:
    service = WorkspaceService(database)
    first = await service.create(WorkspaceInput(name="正常"))
    broken = await service.create(WorkspaceInput(name="损坏"))
    async with database.transaction() as session:
        await session.execute(update(Workspace).where(Workspace.id == broken.id).values(additional_paths={}))

    page = await service.list_workspaces(limit=1)
    assert page.items == (first,) and page.next_offset == 1
    with pytest.raises(DatabaseOperationError) as failure:
        await service.list_workspaces(offset=page.next_offset)
    assert failure.value.error is DatabaseCode.OPERATION_FAILED
