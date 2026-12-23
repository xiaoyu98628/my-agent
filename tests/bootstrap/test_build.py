"""验证启动配置的加载、失败阶段和异常链。"""

from pathlib import Path
from tomllib import TOMLDecodeError
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.bootstrap import build
from app.config.errors import ConfigError
from app.runtime import paths
from app.runtime.codes import RuntimeCode
from app.runtime.errors import DataDirError, HomeDirectoryError


def test_startup_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "state"
    path = directory / "config.toml"
    monkeypatch.setattr(build, "default_config_file", lambda: path)

    first = build.load_startup_settings()
    assert first.config_file == path
    assert path.is_file()
    assert first.database.url.database == str(directory.resolve() / "my-agent.sqlite3")
    assert not (directory / "my-agent.sqlite3").exists()

    path.write_text('[app]\nname = "second"', encoding="utf-8")
    second = build.load_startup_settings()

    assert second.app.name == "second"
    assert first.app.name == "my-agent"


def test_malformed_project_stops_before_loading_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "pyproject.toml").write_text('project = "broken"', encoding="utf-8")
    monkeypatch.setattr(paths, "__file__", str(tmp_path / "app" / "runtime" / "paths.py"))
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    with pytest.raises(build.StartupError) as failure:
        build.load_startup_settings()

    assert failure.value.stage == "data_dir"
    assert isinstance(failure.value.__cause__, ValueError)
    assert isinstance(failure.value.__cause__, DataDirError)
    assert failure.value.__cause__.error is RuntimeCode.INVALID_PROJECT
    assert not (home / ".my-agent").exists()
    assert not (tmp_path / ".my-agent").exists()


def test_home_lookup_failure_preserves_runtime_cause(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(paths, "__file__", str(tmp_path / "app" / "runtime" / "paths.py"))
    original = RuntimeError("private-home-marker")
    with (
        patch.object(Path, "home", side_effect=original),
        patch.object(build, "ensure_config_file") as ensure,
        pytest.raises(build.StartupError) as failure,
    ):
        build.load_startup_settings()

    assert failure.value.stage == "data_dir"
    cause = failure.value.__cause__
    assert isinstance(cause, HomeDirectoryError)
    assert cause.error is RuntimeCode.HOME
    assert cause.__cause__ is original
    ensure.assert_not_called()


@pytest.mark.parametrize(
    ("config", "cause"),
    [
        (b"[invalid", TOMLDecodeError),
        (b'[logging]\nlevel = "TRACE"', ValidationError),
        (b'[database.sqlite]\npath = "../outside.db"', ValueError),
        (b'[database.sqlite]\npath = "credential-key-id"', ConfigError),
    ],
)
def test_config_failure_preserves_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: bytes, cause: type[Exception]
) -> None:
    path = tmp_path / "config.toml"
    monkeypatch.setattr(build, "default_config_file", lambda: path)
    path.write_bytes(config)

    with pytest.raises(build.StartupError) as failure:
        build.load_startup_settings()

    assert failure.value.stage == "config"
    assert isinstance(failure.value.__cause__, cause)
    assert path.read_bytes() == config


def test_unexpected_failure_is_not_a_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail() -> Path:
        raise TypeError("unexpected failure")

    monkeypatch.setattr(build, "default_config_file", fail)
    with pytest.raises(TypeError, match="unexpected failure"):
        build.load_startup_settings()
