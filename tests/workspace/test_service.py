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
from app.workspace.persistence.models import Workspace, WorkspaceGroup
from app.workspace.service import WorkspaceService
from app.workspace.types import WorkspaceAction, WorkspaceInput

pytestmark = pytest.mark.asyncio


async def test_group_name_write_limit_preserves_legacy_reads(database: Database) -> None:
    service = WorkspaceService(database)
    name = "组" * 256
    legacy = name + "名"
    with pytest.raises(WorkspaceValidationError) as creating:
        await service.create_group(legacy)
    assert creating.value.error is WorkspaceCode.INVALID
    group = await service.create_group(name)
    with pytest.raises(WorkspaceValidationError) as renaming:
        await service.rename_group(group.id, name=legacy, expected_revision=group.revision)
    assert renaming.value.error is WorkspaceCode.INVALID
    assert await service.list_groups() == (group,)

    # 模拟引入长度上限前写入的记录，读取时不截断，允许改回合法名称。
    async with database.transaction() as session:
        await session.execute(update(WorkspaceGroup).where(WorkspaceGroup.id == group.id).values(name=legacy))
    assert await service.list_groups() == (replace(group, name=legacy),)
    saved = await service.rename_group(group.id, name=name, expected_revision=group.revision)
    assert saved.name == name and saved.revision == group.revision + 1


async def test_workspace_name_write_limit_preserves_legacy_reads(database: Database) -> None:
    service = WorkspaceService(database)
    config = WorkspaceInput(name="😀" * 256)
    legacy = replace(config, name=config.name + "字")
    with pytest.raises(WorkspaceValidationError) as creating:
        await service.create(legacy)
    assert creating.value.error is WorkspaceCode.INVALID
    item = await service.create(config)
    with pytest.raises(WorkspaceValidationError) as updating:
        await service.update(item.id, config=legacy, expected_revision=item.revision)
    assert updating.value.error is WorkspaceCode.INVALID
    assert (await service.list_workspaces()).items == (item,)

    async with database.transaction() as session:
        await session.execute(update(Workspace).where(Workspace.id == item.id).values(name=legacy.name))
    assert (await service.get(item.id)).config == legacy
    saved = await service.update(item.id, config=config, expected_revision=item.revision)
    assert saved.config == config and saved.revision == item.revision + 1


async def test_group_removal_preserves_projects_and_advances_versions(database: Database) -> None:
    service = WorkspaceService(database)
    group = await service.create_group("个人")
    other = await service.create_group("工作")
    assert await service.list_groups(after_id=group.id) == (other,)
    project = await service.create(WorkspaceInput(name="a", group_id=group.id))
    second = await service.create(WorkspaceInput(name="b", group_id=group.id))
    removed = await service.change_state(second.id, action="delete", expected_revision=second.revision)
    renamed = await service.rename_group(group.id, name="个人项目", expected_revision=group.revision)
    with pytest.raises(WorkspaceError) as stale:
        await service.delete_group(group.id, expected_revision=group.revision)
    assert stale.value.error is WorkspaceCode.CONFLICT
    assert (await service.list_workspaces(group_id=group.id)).items == (project,)
    await service.delete_group(group.id, expected_revision=renamed.revision)
    assert await service.list_groups() == (other,)
    current = await service.get(project.id)
    assert current.config.group_id is None and current.revision == project.revision + 1
    assert (await service.list_workspaces(ungrouped=True)).items == (current,)
    deleted = await service.get(removed.id)
    assert deleted.config.group_id is None and deleted.deleted_at == removed.deleted_at
    assert deleted.revision == removed.revision + 1
    assert renamed.revision == group.revision + 1
    with pytest.raises(WorkspaceError) as old:
        await service.update(project.id, config=project.config, expected_revision=project.revision)
    assert old.value.error is WorkspaceCode.CONFLICT


async def test_group_removal_partial_write_rolls_back(database: Database) -> None:
    service = WorkspaceService(database)
    group = await service.create_group("组")
    first = await service.create(WorkspaceInput(name="a", group_id=group.id))
    other = await service.create(WorkspaceInput(name="b", group_id=group.id))
    async with database.transaction() as session:
        await session.execute(update(Workspace).where(Workspace.id == other.id).values(revision=2**63 - 1))
    with pytest.raises(WorkspaceError) as conflict:
        await service.delete_group(group.id, expected_revision=group.revision)
    assert conflict.value.error is WorkspaceCode.CONFLICT
    assert await service.get(first.id) == first
    unchanged = await service.get(other.id)
    assert unchanged.revision == 2**63 - 1 and unchanged.config.group_id == group.id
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
    current = await service.update(project.id, config=changed, expected_revision=project.revision)
    assert current.config == changed
    async with database.transaction() as session:
        paths = await session.scalar(select(Workspace.additional_paths).where(Workspace.id == project.id))
        assert paths == [str(root.resolve())]
    root.rename(tmp_path / "moved")
    renamed = await service.update(
        project.id, config=replace(changed, name="新名称"), expected_revision=current.revision
    )
    cleared = await service.update(project.id, config=WorkspaceInput(name="无目录"), expected_revision=renamed.revision)
    assert cleared.config.root_path is None and cleared.config.additional_paths == ()
    assert extra.is_dir() and (tmp_path / "moved").is_dir()


async def test_workspace_constraints(database: Database, tmp_path: Path) -> None:
    service = WorkspaceService(database)
    with pytest.raises(WorkspaceError) as missing:
        await service.create(WorkspaceInput(name="失效", group_id=uuid7()))
    assert missing.value.error is WorkspaceCode.GROUP_NOT_FOUND
    config = WorkspaceInput(name="项目", root_path=str(tmp_path))
    saved = await service.create(config)
    await service.change_state(saved.id, action="delete", expected_revision=saved.revision)
    with pytest.raises(WorkspaceError) as duplicate:
        await service.create(config)
    assert duplicate.value.error is WorkspaceCode.ROOT_IN_USE


async def test_views_pinning_and_recovery(database: Database) -> None:
    service = WorkspaceService(database)
    first = await service.create(WorkspaceInput(name="一"))
    second = await service.create(WorkspaceInput(name="二"))
    pinned = await service.change_state(second.id, action="pin", expected_revision=second.revision)
    page = await service.list_workspaces(limit=1)
    assert page.items == (pinned,) and page.next_offset == 1
    last = await service.list_workspaces(limit=1, offset=page.next_offset)
    assert last.items == (first,) and last.next_offset is None
    archived = await service.change_state(second.id, action="archive", expected_revision=pinned.revision)
    assert (await service.list_workspaces(view="archived")).items == (archived,)
    deleted = await service.change_state(second.id, action="delete", expected_revision=archived.revision)
    assert (await service.list_workspaces(view="deleted")).items == (deleted,)
    assert (await service.list_workspaces(view="archived")).items == ()
    with pytest.raises(WorkspaceError) as blocked:
        await service.change_state(second.id, action="unpin", expected_revision=deleted.revision)
    assert blocked.value.error is WorkspaceCode.CONFLICT
    restored = await service.change_state(second.id, action="restore", expected_revision=deleted.revision)
    assert restored.archived_at == archived.archived_at and restored.pinned_at == pinned.pinned_at
    active = await service.change_state(second.id, action="unarchive", expected_revision=restored.revision)
    unpinned = await service.change_state(second.id, action="unpin", expected_revision=active.revision)
    assert (await service.list_workspaces()).items == (first, unpinned)
    snapshots = (second, pinned, archived, deleted, restored, active, unpinned)
    assert [item.revision for item in snapshots] == list(range(1, 8))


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
            expected_revision=project.revision,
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
        await service.update(other.id, config=config, expected_revision=other.revision)
    assert conflict.value.error is WorkspaceCode.ROOT_IN_USE
    assert await service.get(other.id) == other

    await service.change_state(first.id, action="delete", expected_revision=first.revision)
    with pytest.raises(WorkspaceError) as occupied:
        await service.create(WorkspaceInput(name="新项目", root_path=str(tmp_path / "projects" / "MYAGENT")))
    assert occupied.value.error is WorkspaceCode.ROOT_IN_USE


async def test_move_between_groups_and_remove_membership(database: Database) -> None:
    service = WorkspaceService(database)
    first = await service.create_group("一")
    second = await service.create_group("二")
    project = await service.create(WorkspaceInput(name="项目", group_id=first.id))
    moved = await service.update(
        project.id, config=replace(project.config, group_id=second.id), expected_revision=project.revision
    )
    assert (await service.list_workspaces(group_id=first.id)).items == ()
    assert (await service.list_workspaces(group_id=second.id)).items == (moved,)
    assert (await service.list_workspaces(ungrouped=True)).items == ()
    with pytest.raises(WorkspaceValidationError) as invalid:
        await service.list_workspaces(group_id=first.id, ungrouped=True)
    assert invalid.value.error is WorkspaceCode.INVALID

    await service.delete_group(first.id, expected_revision=first.revision)
    with pytest.raises(WorkspaceError) as stale:
        await service.update(project.id, config=project.config, expected_revision=moved.revision)
    assert stale.value.error is WorkspaceCode.GROUP_NOT_FOUND
    assert await service.get(project.id) == moved
    ungrouped = await service.update(
        project.id, config=replace(moved.config, group_id=None), expected_revision=moved.revision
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
    with pytest.raises(WorkspaceError) as active:
        await service.change_state(item.id, action="restore", expected_revision=item.revision)
    assert active.value.error is WorkspaceCode.CONFLICT

    deleted = await service.change_state(item.id, action="delete", expected_revision=item.revision)
    with pytest.raises(WorkspaceError) as blocked:
        await service.update(item.id, config=replace(item.config, name="旧编辑"), expected_revision=deleted.revision)
    assert blocked.value.error is WorkspaceCode.CONFLICT
    assert await service.get(item.id) == deleted


async def test_group_removal_ignores_clock_skew_and_preserves_archived_state(database: Database) -> None:
    service = WorkspaceService(database)
    group = await service.create_group("组")
    first = await service.create(WorkspaceInput(name="活动", group_id=group.id))
    second = await service.create(WorkspaceInput(name="归档", group_id=group.id))
    archived = await service.change_state(second.id, action="archive", expected_revision=second.revision)
    unrelated = await service.create(WorkspaceInput(name="未分组"))
    async with database.transaction() as session:
        await session.execute(
            update(Workspace).where(Workspace.id == first.id).values(updated_at=datetime.now(UTC) + timedelta(days=1))
        )

    await service.delete_group(group.id, expected_revision=group.revision)
    active = await service.get(first.id)
    assert active.config.group_id is None and active.revision == first.revision + 1
    current = await service.get(archived.id)
    assert current.config.group_id is None and current.revision == archived.revision + 1
    assert current.archived_at == archived.archived_at
    assert await service.get(unrelated.id) == unrelated
    assert await service.list_groups() == ()


async def test_same_timestamp_cannot_reuse_a_stale_revision(database: Database) -> None:
    service = WorkspaceService(database)
    saved = await service.create(WorkspaceInput(name="旧名称"))
    assert saved.revision == 1
    async with database.transaction() as session:
        await session.execute(
            update(Workspace).where(Workspace.id == saved.id).values(name="并发写入", revision=Workspace.revision + 1)
        )

    with pytest.raises(WorkspaceError) as conflict:
        await service.update(saved.id, config=saved.config, expected_revision=saved.revision)
    assert conflict.value.error is WorkspaceCode.CONFLICT
    current = await service.get(saved.id)
    assert current.updated_at == saved.updated_at and current.revision == 2
    assert current.config.name == "并发写入"


@pytest.mark.parametrize("value", [False, True, 0, -1, 1.0, "1", None, 2**63])
async def test_all_writes_validate_the_revision_before_lookup(database: Database, value: int) -> None:
    service = WorkspaceService(database)
    missing = uuid7()
    with pytest.raises(WorkspaceValidationError) as rename:
        await service.rename_group(missing, name="改名", expected_revision=value)
    with pytest.raises(WorkspaceValidationError) as delete:
        await service.delete_group(missing, expected_revision=value)
    with pytest.raises(WorkspaceValidationError) as edit:
        await service.update(missing, config=WorkspaceInput(name="编辑"), expected_revision=value)
    with pytest.raises(WorkspaceValidationError) as state:
        await service.change_state(missing, action="pin", expected_revision=value)
    for failure in (rename, delete, edit, state):
        assert failure.value.error is WorkspaceCode.INVALID


@pytest.mark.parametrize("action", ["unknown", None])
async def test_invalid_action_takes_priority_over_missing_or_stale_workspace(
    database: Database, action: WorkspaceAction
) -> None:
    service = WorkspaceService(database)
    saved = await service.create(WorkspaceInput(name="项目"))

    with pytest.raises(WorkspaceValidationError) as missing:
        await service.change_state(uuid7(), action=action, expected_revision=1)
    with pytest.raises(WorkspaceValidationError) as stale:
        await service.change_state(saved.id, action=action, expected_revision=saved.revision + 1)

    assert missing.value.error is stale.value.error is WorkspaceCode.INVALID
    assert await service.get(saved.id) == saved


async def test_missing_records_keep_their_existing_contracts(database: Database) -> None:
    service = WorkspaceService(database)
    missing = uuid7()
    with pytest.raises(WorkspaceError) as edit:
        await service.update(missing, config=WorkspaceInput(name="编辑"), expected_revision=1)
    with pytest.raises(WorkspaceError) as state:
        await service.change_state(missing, action="restore", expected_revision=1)
    with pytest.raises(WorkspaceError) as rename:
        await service.rename_group(missing, name="改名", expected_revision=1)
    with pytest.raises(WorkspaceError) as delete:
        await service.delete_group(missing, expected_revision=1)
    assert edit.value.error is state.value.error is WorkspaceCode.NOT_FOUND
    assert rename.value.error is delete.value.error is WorkspaceCode.CONFLICT


async def test_maximum_revision_never_overflows(database: Database) -> None:
    service = WorkspaceService(database)
    group = await service.create_group("分组")
    item = await service.create(WorkspaceInput(name="工作区"))
    maximum = 2**63 - 1
    async with database.transaction() as session:
        await session.execute(update(WorkspaceGroup).where(WorkspaceGroup.id == group.id).values(revision=maximum))
        await session.execute(update(Workspace).where(Workspace.id == item.id).values(revision=maximum - 1))

    pinned = await service.change_state(item.id, action="pin", expected_revision=maximum - 1)
    assert pinned.revision == maximum
    with pytest.raises(WorkspaceError) as state:
        await service.change_state(item.id, action="archive", expected_revision=maximum)
    with pytest.raises(WorkspaceError) as rename:
        await service.rename_group(group.id, name="超限", expected_revision=maximum)
    assert state.value.error is rename.value.error is WorkspaceCode.CONFLICT
    assert await service.get(item.id) == pinned
    await service.delete_group(group.id, expected_revision=maximum)
    assert await service.list_groups() == ()


async def test_filtered_page_keeps_order_and_counts_only_matching_items(database: Database) -> None:
    service = WorkspaceService(database)
    group = await service.create_group("筛选")
    items = [await service.create(WorkspaceInput(name=str(i), group_id=group.id)) for i in range(5)]
    await service.create(WorkspaceInput(name="其他"))
    pin = await service.change_state(items[4].id, action="pin", expected_revision=1)
    await service.change_state(items[1].id, action="archive", expected_revision=1)
    first = await service.list_workspaces(group_id=group.id, limit=2)
    assert first.items == (pin, items[0]) and first.next_offset == 2
    second = await service.list_workspaces(group_id=group.id, offset=first.next_offset, limit=2)
    assert second.items == (items[2], items[3]) and second.next_offset is None


@pytest.mark.parametrize("invalid", [None, "配置", {"name": "项目"}])
async def test_rejects_non_workspace_input(database: Database, invalid: WorkspaceInput) -> None:
    service = WorkspaceService(database)
    with pytest.raises(WorkspaceValidationError) as create:
        await service.create(invalid)
    with pytest.raises(WorkspaceValidationError) as edit:
        await service.update(uuid7(), config=invalid, expected_revision=1)
    assert create.value.error is edit.value.error is WorkspaceCode.INVALID


async def test_stale_group_rename_cannot_change_name(database: Database) -> None:
    service = WorkspaceService(database)
    original = await service.create_group("一")
    renamed = await service.rename_group(original.id, name="二", expected_revision=original.revision)
    assert original.revision == 1 and renamed.revision == 2
    with pytest.raises(WorkspaceError) as stale:
        await service.rename_group(original.id, name="三", expected_revision=original.revision)
    assert stale.value.error is WorkspaceCode.CONFLICT
    assert await service.list_groups() == (renamed,)
