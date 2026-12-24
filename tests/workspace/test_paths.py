"""验证工作区输入约束、目录别名和数量边界。"""

import errno
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from app.workspace.codes import WorkspaceCode
from app.workspace.errors import WorkspaceValidationError
from app.workspace.paths import normalize_directories
from app.workspace.types import WorkspaceInput


@pytest.mark.parametrize("name", ["", "   ", "换\n行", "无效\x00名称"])
def test_invalid_workspace_name(name: str) -> None:
    with pytest.raises(WorkspaceValidationError) as error:
        WorkspaceInput(name=name)
    assert error.value.error is WorkspaceCode.INVALID


def test_invalid_directories_and_aliases(tmp_path: Path) -> None:
    root, alias, file = tmp_path / "root", tmp_path / "alias", tmp_path / "file"
    root.mkdir()
    alias.symlink_to(root, target_is_directory=True)
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "missing", target_is_directory=True)
    file.write_text("example", encoding="utf-8")
    for path in (str(file), str(dangling), str(alias), str(root), "relative", str(root) + "\x00"):
        with pytest.raises(WorkspaceValidationError) as bad:
            normalize_directories(WorkspaceInput(name="项目", root_path=str(root), additional_paths=(path,)))
        assert bad.value.error is WorkspaceCode.PATH
    assert not (tmp_path / "missing").exists()


def test_directory_case_follows_filesystem(tmp_path: Path) -> None:
    upper, lower = tmp_path / "Project", tmp_path / "project"
    upper.mkdir()
    lower.mkdir(exist_ok=True)
    config = WorkspaceInput(name="项目", root_path=str(upper), additional_paths=(str(lower),))
    if upper.samefile(lower):
        with pytest.raises(WorkspaceValidationError) as duplicate:
            normalize_directories(config)
        assert duplicate.value.error is WorkspaceCode.PATH
    else:
        assert normalize_directories(config).additional_paths == (str(lower.resolve()),)


@pytest.mark.skipif(sys.platform != "darwin", reason="仅 macOS 使用 F_GETPATH 读取目录的实际名称")
def test_directory_lookup_failure_closes_descriptor(tmp_path: Path) -> None:
    import fcntl

    failure = OSError(errno.EIO, "模拟路径读取失败")
    with patch.object(fcntl, "fcntl", side_effect=failure) as lookup:
        with pytest.raises(WorkspaceValidationError) as invalid:
            normalize_directories(WorkspaceInput(name="项目", root_path=str(tmp_path)))

    assert invalid.value.error is WorkspaceCode.PATH
    assert invalid.value.__cause__ is failure
    with pytest.raises(OSError) as closed:
        os.fstat(lookup.call_args.args[0])
    assert closed.value.errno == errno.EBADF


def test_additional_paths_need_root_and_allow_up_to_fifteen(tmp_path: Path) -> None:
    folders = [tmp_path / str(n) for n in range(16)]
    for folder in folders:
        folder.mkdir()
    extras = tuple(map(str, folders))
    with pytest.raises(WorkspaceValidationError):
        WorkspaceInput(name="无主目录", additional_paths=extras[:1])
    with pytest.raises(WorkspaceValidationError):
        WorkspaceInput(name="过多", root_path=str(tmp_path), additional_paths=extras)
    config = WorkspaceInput(name="边界", root_path=str(tmp_path), additional_paths=extras[:15])
    assert normalize_directories(config).additional_paths == tuple(str(folder.resolve()) for folder in folders[:15])
