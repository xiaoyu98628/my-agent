"""验证应用和迁移共用的数据库地址，不连接真实数据库。"""

from pathlib import Path

import pytest
from pydantic import SecretStr

from app.config.database import DatabaseSettings, PostgreSQLSettings, SQLiteSettings
from app.storage.connection import build_database_url


def test_default_sqlite_url_ignores_working_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "data"
    monkeypatch.chdir(tmp_path)

    url = build_database_url(DatabaseSettings(), data_dir=directory)

    assert url.drivername == "sqlite+aiosqlite"
    assert url.database == str(directory.resolve() / "my-agent.sqlite3")
    assert not directory.exists()


def test_nested_sqlite_path_does_not_create_directories(tmp_path: Path) -> None:
    path = Path("数据库") / "local data.sqlite3"
    settings = DatabaseSettings(sqlite=SQLiteSettings(path=path))

    url = build_database_url(settings, data_dir=tmp_path)

    assert url.database == str(tmp_path.resolve() / path)
    assert not (tmp_path / path.parent).exists()


def test_relative_data_directory_is_rejected() -> None:
    with pytest.raises(ValueError, match="绝对路径"):
        build_database_url(DatabaseSettings(), data_dir=Path("data"))


@pytest.mark.parametrize("name", ["", "  ", "..", "../outside.db", "sub/../main.db", ":memory:", "bad\x00name"])
def test_invalid_sqlite_path(tmp_path: Path, name: str) -> None:
    settings = DatabaseSettings(sqlite=SQLiteSettings(path=Path(name)))

    with pytest.raises(ValueError):
        build_database_url(settings, data_dir=tmp_path)


def test_absolute_path_inside_data_dir_is_also_rejected(tmp_path: Path) -> None:
    settings = DatabaseSettings(sqlite=SQLiteSettings(path=tmp_path / "main.db"))

    with pytest.raises(ValueError):
        build_database_url(settings, data_dir=tmp_path)


def test_database_target_cannot_be_a_directory(tmp_path: Path) -> None:
    (tmp_path / "my-agent.sqlite3").mkdir()

    with pytest.raises(ValueError):
        build_database_url(DatabaseSettings(), data_dir=tmp_path)


def test_symlink_cannot_escape_data_dir(tmp_path: Path) -> None:
    directory = tmp_path / "data"
    directory.mkdir()
    try:
        (directory / "link").symlink_to(tmp_path, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"当前环境无法创建目录符号链接：{exc}")

    settings = DatabaseSettings(sqlite=SQLiteSettings(path=Path("link/outside.db")))
    with pytest.raises(ValueError):
        build_database_url(settings, data_dir=directory)
    assert not (tmp_path / "outside.db").exists()


@pytest.mark.parametrize("password", [None, "example@:/#%"], ids=["no-password", "special-characters"])
def test_postgresql_url(tmp_path: Path, password: str | None) -> None:
    target = PostgreSQLSettings(
        host="db.example.test",
        port=5433,
        username="demo",
        password=SecretStr(password) if password is not None else None,
        database="agent_test",
    )
    settings = DatabaseSettings(driver="postgresql", postgresql=target)
    directory = tmp_path / "unused"

    url = build_database_url(settings, data_dir=directory)

    assert url.drivername == "postgresql+asyncpg"
    assert (url.host, url.port, url.username, url.database) == ("db.example.test", 5433, "demo", "agent_test")
    assert url.password == password
    if password is not None:
        assert password not in str(url)
        assert password not in repr(url)
    assert not directory.exists()
