"""验证分组、目录快照、版本冲突和工作区的生命周期。"""

import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid7

import pytest
from sqlalchemy import select, update

from app.storage.codes import DatabaseCode
from app.storage.database import Database
from app.storage.errors import DatabaseOperationError
from app.workspace.codes import WorkspaceCode
from app.workspace.errors import WorkspaceError, WorkspaceValidationError
from app.workspace.persistence.models import Workspace
from app.workspace.service import WorkspaceService
from app.workspace.types import WorkspaceInput

pytestmark = pytest.mark.asyncio


async def test_group_removal_preserves_projects_and_advances_versions(database: Database) -> None:
    service = WorkspaceService(database)
    group = await service.create_group("个人")
    other = await service.create_group("工作")
    assert await service.list_groups(after_id=group.id) == (other,)
    project = await service.create(WorkspaceInput(name="a", group_id=group.id))
    second = await service.create(WorkspaceInput(name="b", group_id=group.id))
    removed = await service.change_state(second.id, action="delete", expected_updated_at=second.updated_at)
    renamed = await service.rename_group(group.id, name="个人项目", expected_updated_at=group.updated_at)
    with pytest.raises(WorkspaceError) as stale:
        await service.delete_group(group.id, expected_updated_at=group.updated_at)
    assert stale.value.error is WorkspaceCode.CONFLICT
    assert (await service.list_workspaces(group_id=group.id)).items == (project,)
    await service.delete_group(group.id, expected_updated_at=renamed.updated_at)
    assert await service.list_groups() == (other,)
    current = await service.get(project.id)
    assert current.config.group_id is None and current.updated_at > project.updated_at
    assert (await service.list_workspaces(ungrouped=True)).items == (current,)
    deleted = await service.get(removed.id)
    assert deleted.config.group_id is None and deleted.deleted_at == removed.deleted_at
    with pytest.raises(WorkspaceError) as old:
        await service.update(project.id, config=project.config, expected_updated_at=project.updated_at)
    assert old.value.error is WorkspaceCode.CONFLICT


async def test_group_removal_partial_write_rolls_back(database: Database) -> None:
    service = WorkspaceService(database)
    group = await service.create_group("组")
    first = await service.create(WorkspaceInput(name="a", group_id=group.id))
    other = await service.create(WorkspaceInput(name="b", group_id=group.id))
    async with database.transaction() as session:
        await session.execute(
            update(Workspace).where(Workspace.id == other.id).values(updated_at=datetime.now(UTC) + timedelta(days=1))
        )
    with pytest.raises(WorkspaceError) as conflict:
        await service.delete_group(group.id, expected_updated_at=group.updated_at)
    assert conflict.value.error is WorkspaceCode.CONFLICT
    assert await service.get(first.id) == first
    assert await service.list_groups() == (group,)


async def test_directories_switch_remove_and_offline_rename(database: Database, tmp_path: Path) -> None:
    service = WorkspaceService(database)
    root, extra = tmp_path / "a", tmp_path / "b"
    root.mkdir()
    extra.mkdir()
    config = WorkspaceInput(name="开发", root_path=str(root), additional_paths=(str(extra),))
    project = await service.create(config)
    assert await service.get(project.id) == project
    changed = replace(config, root_path=str(extra), additional_paths=(str(root),))
    current = await service.update(project.id, config=changed, expected_updated_at=project.updated_at)
    assert current.config == changed
    async with database.transaction() as session:
        paths = await session.scalar(select(Workspace.additional_paths).where(Workspace.id == project.id))
        assert paths == [str(root.resolve())]
    root.rename(tmp_path / "moved")
    renamed = await service.update(
        project.id, config=replace(changed, name="新名称"), expected_updated_at=current.updated_at
    )
    cleared = await service.update(
        project.id, config=WorkspaceInput(name="无目录"), expected_updated_at=renamed.updated_at
    )
    assert cleared.config.root_path is None and cleared.config.additional_paths == ()
    assert extra.is_dir() and (tmp_path / "moved").is_dir()


async def test_workspace_constraints(database: Database, tmp_path: Path) -> None:
    service = WorkspaceService(database)
    with pytest.raises(WorkspaceError) as missing:
        await service.create(WorkspaceInput(name="失效", group_id=uuid7()))
    assert missing.value.error is WorkspaceCode.GROUP_NOT_FOUND
    config = WorkspaceInput(name="项目", root_path=str(tmp_path))
    saved = await service.create(config)
    await service.change_state(saved.id, action="delete", expected_updated_at=saved.updated_at)
    with pytest.raises(WorkspaceError) as duplicate:
        await service.create(config)
    assert duplicate.value.error is WorkspaceCode.ROOT_IN_USE


async def test_views_pinning_and_recovery(database: Database) -> None:
    service = WorkspaceService(database)
    first = await service.create(WorkspaceInput(name="一"))
    second = await service.create(WorkspaceInput(name="二"))
    pinned = await service.change_state(second.id, action="pin", expected_updated_at=second.updated_at)
    page = await service.list_workspaces(limit=1)
    assert page.items == (pinned,) and page.next_offset == 1
    last = await service.list_workspaces(limit=1, offset=page.next_offset)
    assert last.items == (first,) and last.next_offset is None
    archived = await service.change_state(second.id, action="archive", expected_updated_at=pinned.updated_at)
    assert (await service.list_workspaces(view="archived")).items == (archived,)
    deleted = await service.change_state(second.id, action="delete", expected_updated_at=archived.updated_at)
    assert (await service.list_workspaces(view="deleted")).items == (deleted,)
    assert (await service.list_workspaces(view="archived")).items == ()
    with pytest.raises(WorkspaceError) as blocked:
        await service.change_state(second.id, action="unpin", expected_updated_at=deleted.updated_at)
    assert blocked.value.error is WorkspaceCode.CONFLICT
    restored = await service.change_state(second.id, action="restore", expected_updated_at=deleted.updated_at)
    assert restored.archived_at == archived.archived_at and restored.pinned_at == pinned.pinned_at
    active = await service.change_state(second.id, action="unarchive", expected_updated_at=restored.updated_at)
    unpinned = await service.change_state(second.id, action="unpin", expected_updated_at=active.updated_at)
    assert (await service.list_workspaces()).items == (first, unpinned)


@pytest.mark.parametrize("value", [True, 0, -1, 201])
async def test_page_limit(database: Database, value: int) -> None:
    service = WorkspaceService(database)
    for query in (service.list_workspaces, service.list_groups):
        with pytest.raises(WorkspaceValidationError) as caught:
            await query(limit=value)
        assert caught.value.error is WorkspaceCode.INVALID


@pytest.mark.parametrize("invalid", [{}, ["relative"], [4], [None]])
async def test_malformed_directory_json(database: Database, tmp_path: Path, invalid: object) -> None:
    service = WorkspaceService(database)
    saved = await service.create(WorkspaceInput(name="项目", root_path=str(tmp_path)))
    async with database.transaction() as session:
        await session.execute(update(Workspace).where(Workspace.id == saved.id).values(additional_paths=invalid))
    with pytest.raises(DatabaseOperationError) as error:
        await service.get(saved.id)
    assert error.value.error is DatabaseCode.OPERATION_FAILED


async def test_shared_extra_and_duplicate_root_update(database: Database, tmp_path: Path) -> None:
    service = WorkspaceService(database)
    main, ref, alias = tmp_path / "main", tmp_path / "ref", tmp_path / "alias"
    main.mkdir()
    ref.mkdir()
    alias.symlink_to(ref, target_is_directory=True)
    reference = await service.create(WorkspaceInput(name="参考", root_path=str(ref)))
    project = await service.create(WorkspaceInput(name="项目", root_path=str(main), additional_paths=(str(alias),)))
    assert project.config.additional_paths == (reference.config.root_path,)
    with pytest.raises(WorkspaceError) as duplicate:
        await service.update(
            project.id,
            config=WorkspaceInput(name="冲突", root_path=str(alias)),
            expected_updated_at=project.updated_at,
        )
    assert duplicate.value.error is WorkspaceCode.ROOT_IN_USE
    assert await service.get(project.id) == project


@pytest.mark.skipif(sys.platform != "darwin", reason="验证 macOS 主目录实际大小写与唯一约束")
async def test_macos_root_case_across_workspaces(database: Database, tmp_path: Path) -> None:
    service = WorkspaceService(database)
    root = tmp_path / "Projects" / "MyAgent"
    alias = tmp_path / "PROJECTS" / "myagent"
    root.mkdir(parents=True)
    alias.mkdir(parents=True, exist_ok=True)
    first = await service.create(WorkspaceInput(name="项目", root_path=str(alias)))
    config = WorkspaceInput(name="另一个项目", root_path=str(root))

    # 大小写敏感的卷上，两个不同目录可以分别作为主目录。
    if not root.samefile(alias):
        second = await service.create(config)
        assert second.config.root_path != first.config.root_path
        return

    assert first.config.root_path == str(root.resolve())
    with pytest.raises(WorkspaceError) as duplicate:
        await service.create(config)
    assert duplicate.value.error is WorkspaceCode.ROOT_IN_USE

    other = await service.create(WorkspaceInput(name="参考", root_path=str(tmp_path), additional_paths=(str(alias),)))
    assert other.config.additional_paths == (first.config.root_path,)
    with pytest.raises(WorkspaceError) as conflict:
        await service.update(other.id, config=config, expected_updated_at=other.updated_at)
    assert conflict.value.error is WorkspaceCode.ROOT_IN_USE
    assert await service.get(other.id) == other

    await service.change_state(first.id, action="delete", expected_updated_at=first.updated_at)
    with pytest.raises(WorkspaceError) as occupied:
        await service.create(WorkspaceInput(name="新项目", root_path=str(tmp_path / "projects" / "MYAGENT")))
    assert occupied.value.error is WorkspaceCode.ROOT_IN_USE


async def test_move_between_groups_and_remove_membership(database: Database) -> None:
    service = WorkspaceService(database)
    first = await service.create_group("一")
    second = await service.create_group("二")
    project = await service.create(WorkspaceInput(name="项目", group_id=first.id))
    moved = await service.update(
        project.id, config=replace(project.config, group_id=second.id), expected_updated_at=project.updated_at
    )
    assert (await service.list_workspaces(group_id=first.id)).items == ()
    assert (await service.list_workspaces(group_id=second.id)).items == (moved,)
    assert (await service.list_workspaces(ungrouped=True)).items == ()
    with pytest.raises(WorkspaceValidationError) as invalid:
        await service.list_workspaces(group_id=first.id, ungrouped=True)
    assert invalid.value.error is WorkspaceCode.INVALID

    await service.delete_group(first.id, expected_updated_at=first.updated_at)
    with pytest.raises(WorkspaceError) as stale:
        await service.update(project.id, config=project.config, expected_updated_at=moved.updated_at)
    assert stale.value.error is WorkspaceCode.GROUP_NOT_FOUND
    assert await service.get(project.id) == moved
    ungrouped = await service.update(
        project.id, config=replace(moved.config, group_id=None), expected_updated_at=moved.updated_at
    )
    assert (await service.list_workspaces(ungrouped=True)).items == (ungrouped,)


async def test_pagination_bounds(database: Database) -> None:
    service = WorkspaceService(database)
    for offset in (True, -1, 2**63):
        with pytest.raises(WorkspaceValidationError) as error:
            await service.list_workspaces(offset=offset)
        assert error.value.error is WorkspaceCode.INVALID
    last = await service.list_workspaces(offset=2**63 - 1, limit=200)
    assert last.items == () and last.next_offset is None
    assert await service.list_groups(limit=200) == ()


async def test_versions_and_deleted_workspace_edits(database: Database) -> None:
    service = WorkspaceService(database)
    with pytest.raises(WorkspaceError) as missing:
        await service.get(uuid7())
    assert missing.value.error is WorkspaceCode.NOT_FOUND

    item = await service.create(WorkspaceInput(name="原项目"))
    for invalid in (item.updated_at.replace(tzinfo=None), datetime.max.replace(tzinfo=UTC)):
        with pytest.raises(WorkspaceValidationError) as bad_version:
            await service.change_state(item.id, action="pin", expected_updated_at=invalid)
        assert bad_version.value.error is WorkspaceCode.INVALID
    with pytest.raises(WorkspaceError) as active:
        await service.change_state(item.id, action="restore", expected_updated_at=item.updated_at)
    assert active.value.error is WorkspaceCode.CONFLICT

    deleted = await service.change_state(item.id, action="delete", expected_updated_at=item.updated_at)
    with pytest.raises(WorkspaceError) as blocked:
        await service.update(
            item.id, config=replace(item.config, name="旧编辑"), expected_updated_at=deleted.updated_at
        )
    assert blocked.value.error is WorkspaceCode.CONFLICT
    assert await service.get(item.id) == deleted
