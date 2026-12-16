"""验证启动路径、配置来源和数据文件的解析规则。"""

from pathlib import Path

import pytest

from app.runtime.paths import resolve_data_file, resolve_paths


def test_source_paths_ignore_working_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "project"
    monkeypatch.chdir(tmp_path)

    paths = resolve_paths(project_root=project)

    assert paths.data_dir == project.resolve() / ".my-agent"
    assert paths.config_file == paths.data_dir / "config.toml"
    assert paths.use_default_config
    assert not project.exists()


def test_installed_paths_use_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    paths = resolve_paths(project_root=None)

    assert paths.data_dir == tmp_path.resolve() / ".my-agent"
    assert not paths.data_dir.exists()


def test_explicit_paths_use_working_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    paths = resolve_paths(
        project_root=None,
        data_dir="state",
        config_file="config/custom.toml",
    )

    assert paths.data_dir == tmp_path.resolve() / "state"
    assert paths.config_file == tmp_path.resolve() / "config/custom.toml"
    assert not paths.use_default_config
    assert not paths.config_file.exists()


def test_explicit_default_filename_is_still_explicit(tmp_path: Path) -> None:
    paths = resolve_paths(
        project_root=None,
        data_dir=tmp_path,
        config_file=tmp_path / "config.toml",
    )

    assert not paths.use_default_config


def test_data_file_resolution(tmp_path: Path) -> None:
    directory = tmp_path / "state"
    external = tmp_path / "external.sqlite3"

    assert resolve_data_file(directory, "db.sqlite3") == directory.resolve() / "db.sqlite3"
    assert resolve_data_file(directory, external) == external.resolve()


@pytest.mark.parametrize("value", ["", "   ", "a\x00b"])
def test_invalid_paths_are_rejected(value: str) -> None:
    with pytest.raises(ValueError, match="data_dir"):
        resolve_paths(
            project_root=None,
            data_dir=value,
        )
