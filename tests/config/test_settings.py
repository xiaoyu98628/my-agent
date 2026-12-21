"""验证模型默认值、配置校验和数据库选择。"""

import tomllib
from inspect import signature
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.config.database import DatabaseSettings
from app.config.loader import ensure_config_file, read_config_file
from app.config.settings import Settings
from app.runtime import paths


def test_no_argument_models_distinguish_defaults_from_selected_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 隔离路径定位函数本身，兼顾 Pydantic 在定义字段时就保存的默认工厂。
    monkeypatch.setattr(paths, "__file__", str(tmp_path / "app" / "runtime" / "paths.py"))
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "my-agent"\n', encoding="utf-8")
    directory = tmp_path / ".my-agent"
    directory.mkdir()
    path = directory / "config.toml"
    path.write_text(
        '[database]\ndriver = "postgresql"\n[database.postgresql]\n'
        'username = "demo"\ndatabase = "example"\nschema_name = "public"\n',
        encoding="utf-8",
    )

    # 除了能实例化，两个公开构造签名也应允许省略所有参数。
    signature(Settings).bind()
    signature(DatabaseSettings).bind()
    defaults = DatabaseSettings()
    selected = Settings()
    assert defaults.url.database == str(directory.resolve() / "my-agent.sqlite3")
    assert defaults.url.drivername == "sqlite+aiosqlite"
    assert selected.config_file == path
    assert selected.database.url.drivername == "postgresql+asyncpg"
    assert selected.database.url.database == "example"
    assert not (directory / "my-agent.sqlite3").exists()


def test_template_postgresql_example_is_usable(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    ensure_config_file(path)
    template = path.read_text(encoding="utf-8")
    base, header, example = template.partition("# [database.postgresql]")
    assert header
    # 只启用模板中的示例赋值，保留说明文字的注释。
    base = base.replace('driver = "sqlite"', 'driver = "postgresql"', 1)
    lines = [line.removeprefix("# ") if " = " in line else line for line in example.splitlines()]
    path.write_text(
        base + header.removeprefix("# ") + "\n".join(lines),
        encoding="utf-8",
    )
    settings = Settings(config_file=path).database
    assert settings.postgresql is not None
    assert settings.url.drivername == "postgresql+asyncpg"
    assert settings.url.username == settings.postgresql.username
    assert settings.url.database == settings.postgresql.database
    assert settings.url.password is None
    database = read_config_file(path)["database"]
    assert isinstance(database, dict)
    assert settings.postgresql.model_dump(exclude_none=True) == database["postgresql"]


def test_driver_override_keeps_other_toml_values_and_directory(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[database]\ndriver = "postgresql"\n[database.postgresql]\n'
        'username = "demo"\ndatabase = "example"\nschema_name = "public"\n'
        '[database.sqlite]\npath = "nested/test.db"\ntimeout_seconds = 8\n',
        encoding="utf-8",
    )
    original = Settings(config_file=path)
    overridden = Settings(config_file=path, database={"driver": "sqlite"})
    assert overridden.database.url.database == str(tmp_path.resolve() / "nested/test.db")
    assert overridden.database.sqlite.timeout_seconds == 8
    assert overridden.database.postgresql == original.database.postgresql
    assert original.database.url.drivername == "postgresql+asyncpg"
    assert Settings(config_file=path) == original
    assert not (tmp_path / "nested").exists()


def test_explicit_paths_keep_database_locations_independent(tmp_path: Path) -> None:
    first = tmp_path / "first" / "config.toml"
    second = tmp_path / "second" / "config.toml"
    first.parent.mkdir()
    first.write_text('[app]\nname = "first"', encoding="utf-8")
    with patch.object(paths, "data_dir", side_effect=AssertionError):
        a = Settings(config_file=first)
        b = Settings(config_file=second, database={"sqlite": {"path": "sub/second.db"}})

    assert a.database.url.database == str(first.parent.resolve() / "my-agent.sqlite3")
    assert b.database.url.database == str(second.parent.resolve() / "sub/second.db")
    assert a.database.data_dir == first.parent
    assert b.database.data_dir == second.parent
    assert not second.parent.exists()


def test_defaults_match_template(tmp_path: Path) -> None:
    template = tmp_path / "generated.toml"
    ensure_config_file(template)
    generated = Settings(config_file=template)
    empty = tmp_path / "empty.toml"
    empty.write_bytes(b"")

    defaults = Settings(config_file=empty)

    assert defaults.app == generated.app
    assert defaults.logging == generated.logging
    assert defaults.logging.level == "INFO"
    assert defaults.database == generated.database
    assert defaults.database.selected == defaults.database.sqlite


@pytest.mark.parametrize(
    "content",
    [
        '[app]\nname = ""',
        '[app]\ndata_dir = "other"',
        '[logging]\nlevel = "TRACE"',
        '[logging]\nstream = "stdout"',
        '[databse]\ndriver = "postgresql"',
        'database = "sqlite"',
        '[database]\ndirver = "postgresql"',
        '[database]\ndriver = "mysql"',
        '[database]\ndriver = "postgresql"',
        "[database.sqlite]\ntimeout_seconds = 0",
        "[database.sqlite]\ntimeout_seconds = inf",
    ],
)
def test_invalid_settings(tmp_path: Path, content: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(ValidationError):
        Settings(config_file=path)


@pytest.mark.parametrize("level", ["DEBUG", "INFO", "WARNING", "ERROR"])
def test_logging_level(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(f'[logging]\nlevel = "{level}"', encoding="utf-8")
    monkeypatch.setenv("LOGGING", '{"level":"TRACE"}')

    assert Settings(config_file=path).logging.level == level


def test_cannot_redirect_config(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('config_file = "other.toml"', encoding="utf-8")

    with pytest.raises(ValueError, match="TOML 中不能指定 config_file"):
        Settings(config_file=path)


def test_postgresql_selection(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[database]\ndriver = "postgresql"\n[database.postgresql]\n'
        'database = "test_db"\nusername = "test_user"\nschema_name = "public"\n',
        encoding="utf-8",
    )

    database = Settings(config_file=path).database

    assert database.postgresql is not None
    assert database.selected == database.postgresql
    assert database.postgresql.database == "test_db"
    assert database.postgresql.schema_name == "public"
    assert database.url.drivername == "postgresql+asyncpg"
    assert database.url.database == "test_db"


def test_existing_postgresql_config_requires_explicit_schema(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[database]\ndriver = "postgresql"\n[database.postgresql]\ndatabase = "test_db"\nusername = "test_user"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValidationError) as caught:
        Settings(config_file=path)
    assert [(error["loc"], error["type"]) for error in caught.value.errors()] == [
        (("database", "postgresql", "schema_name"), "missing")
    ]


def test_missing_file_is_read_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "state"
    monkeypatch.setattr(paths, "data_dir", lambda: directory)

    settings = Settings()

    assert settings.config_file == directory / "config.toml"
    assert settings.database.data_dir == directory
    assert settings.database.url.database == str(directory.resolve() / "my-agent.sqlite3")
    assert not directory.exists()


def test_one_document_and_explicit_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[app]\nname = "from-file"\n[logging]\nlevel = "DEBUG"\n'
        '[database.sqlite]\npath = "db/local.db"\ntimeout_seconds = 12\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("DATABASE", '{"driver":"postgresql"}')
    monkeypatch.setenv("CONFIG_FILE", str(tmp_path / "unrelated.toml"))
    with patch.object(paths, "data_dir", side_effect=AssertionError), patch("tomllib.load", wraps=tomllib.load) as load:
        settings = Settings(config_file=path, database={"sqlite": {"timeout_seconds": 9}})
        load.assert_called_once()

    assert settings.app.name == "from-file"
    assert settings.logging.level == "DEBUG"
    assert settings.database.sqlite.timeout_seconds == 9
    assert settings.database.url.database == str(tmp_path.resolve() / "db" / "local.db")
    assert not (tmp_path / "db").exists()
    assert "data_dir" not in settings.model_dump()["database"]
    assert "url" not in settings.model_dump()["database"]


def test_toml_cannot_set_database_directory(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[database]\ndata_dir = "other"', encoding="utf-8")
    with pytest.raises(ValueError, match=r"database\.data_dir"):
        Settings(config_file=path)


def test_relative_config_path_rejected() -> None:
    with pytest.raises(ValueError, match="绝对路径"):
        Settings(config_file=Path("config.toml"))


def test_unreadable_config_does_not_fall_back_to_sqlite(tmp_path: Path) -> None:
    with patch.object(Path, "open", side_effect=PermissionError), pytest.raises(PermissionError):
        Settings(config_file=tmp_path / "config.toml")


def test_dangling_link_does_not_fall_back_to_sqlite(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    try:
        path.symlink_to(tmp_path / "missing.toml")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"当前环境无法创建文件符号链接：{exc}")

    ensure_config_file(path)
    with pytest.raises(FileNotFoundError):
        Settings(config_file=path)
    assert path.is_symlink()
