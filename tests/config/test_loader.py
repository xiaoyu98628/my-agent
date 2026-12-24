"""验证配置初始化、文件保护和配置来源。"""

import os
import stat
from concurrent.futures import ThreadPoolExecutor
from importlib.resources import files
from pathlib import Path
from tomllib import TOMLDecodeError

import pytest

from app.config.loader import ensure_config_file, read_config_file
from app.config.settings import Settings


def test_read_config_file_does_not_create_or_enrich_toml(tmp_path: Path) -> None:
    path = tmp_path / "state" / "config.toml"
    assert read_config_file(path) == {}
    assert not path.parent.exists()

    path.parent.mkdir()
    path.write_text('[database.sqlite]\npath = "local.db"\n', encoding="utf-8")
    assert read_config_file(path) == {"database": {"sqlite": {"path": "local.db"}}}


def test_first_run(tmp_path: Path) -> None:
    path = tmp_path / "data" / "config.toml"
    ensure_config_file(path)
    settings = Settings(config_file=path)

    template = files("app.config").joinpath("deploy", "config.toml")
    assert path.read_bytes() == template.read_bytes()
    assert settings.config_file == path
    assert settings.app.name == "my-agent"
    assert settings.database.sqlite.path == Path("my-agent.sqlite3")
    assert "config_file" not in settings.model_dump()


def test_existing_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "config.toml"
    content = b'# keep this comment\n[app]\nname = "local"\n'
    path.write_bytes(content)
    monkeypatch.setenv("APP", '{"name":"env"}')
    monkeypatch.setenv("DATABASE", '{"driver":"postgresql"}')

    ensure_config_file(path)
    settings = Settings(config_file=path)

    assert settings.app.name == "local"
    assert settings.database.driver == "sqlite"
    assert path.read_bytes() == content


def test_invalid_toml_is_preserved(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_bytes(b"[app")

    ensure_config_file(path)
    with pytest.raises(TOMLDecodeError):
        Settings(config_file=path)

    assert path.read_bytes() == b"[app"


def test_directory_is_not_a_file(tmp_path: Path) -> None:
    with pytest.raises(IsADirectoryError):
        Settings(config_file=tmp_path)


def test_concurrent_initialization(tmp_path: Path) -> None:
    path = tmp_path / "data" / "config.toml"

    def initialize() -> Settings:
        ensure_config_file(path)
        return Settings(config_file=path)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(initialize) for _ in range(4)]
        results = [future.result() for future in futures]

    assert all(item == results[0] for item in results)
    assert path.read_bytes() == files("app.config").joinpath("deploy", "config.toml").read_bytes()


@pytest.mark.skipif(os.name != "posix", reason="仅验证 POSIX 文件权限")
def test_private_first_run_preserves_existing_permissions(tmp_path: Path) -> None:
    path = tmp_path / "state" / "config.toml"
    ensure_config_file(path)
    assert stat.S_IMODE(path.parent.stat().st_mode) & 0o077 == 0
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    path.parent.chmod(0o750)
    path.chmod(0o640)
    ensure_config_file(path)
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o750
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
