"""验证配置初始化、文件保护和配置来源。"""

from concurrent.futures import ThreadPoolExecutor
from importlib.resources import files
from pathlib import Path
from tomllib import TOMLDecodeError

import pytest

from app.config.loader import load_settings


def test_first_run(tmp_path: Path) -> None:
    path = tmp_path / "data" / "config.toml"
    settings = load_settings(path)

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

    settings = load_settings(path)

    assert settings.app.name == "local"
    assert settings.database.driver == "sqlite"
    assert path.read_bytes() == content


def test_invalid_toml_is_preserved(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_bytes(b"[app")

    with pytest.raises(TOMLDecodeError):
        load_settings(path)

    assert path.read_bytes() == b"[app"


def test_directory_is_not_a_file(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="配置文件不可用"):
        load_settings(tmp_path)


def test_concurrent_initialization(tmp_path: Path) -> None:
    path = tmp_path / "data" / "config.toml"

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(load_settings, [path] * 4))

    assert all(item == results[0] for item in results)
    assert path.read_bytes() == files("app.config").joinpath("deploy", "config.toml").read_bytes()
