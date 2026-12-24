"""验证 SQLite 不占用应用文件，以及数据库配置的 TOML 类型。"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.bootstrap.diagnostics import StartupDiagnostic, startup_diagnostic
from app.config.codes import ConfigCode
from app.config.database import DatabaseSettings, SQLiteSettings
from app.config.errors import ConfigError
from app.config.settings import Settings


@pytest.mark.parametrize(
    "name",
    [
        "config.toml",
        "config.toml.lock",
        "credential-key-id",
        "credential-key-id.lock",
        "credential-key-id.pending",
        "CREDENTIAL-KEY-ID",
        "credential-key-id/local.db",
    ],
)
def test_reserved_path_is_rejected_before_creation(tmp_path: Path, name: str) -> None:
    settings = DatabaseSettings(data_dir=tmp_path, sqlite=SQLiteSettings(path=Path(name)))

    with pytest.raises(ConfigError) as caught:
        _ = settings.url

    assert caught.value.error is ConfigCode.SQLITE_FILE
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("name", ["local.toml", "local.toml.lock"])
def test_custom_config_file_is_protected(tmp_path: Path, name: str) -> None:
    path = tmp_path / "local.toml"
    path.write_text(f'[database.sqlite]\npath = "{name}"\n', encoding="utf-8")

    with pytest.raises(ValidationError) as caught:
        Settings(config_file=path)

    assert startup_diagnostic(caught.value) == StartupDiagnostic(
        ConfigCode.SQLITE_FILE, field="database.sqlite.path", error_count=1
    )


def test_index_uses_config_directory_when_database_root_is_injected(tmp_path: Path) -> None:
    database = DatabaseSettings(data_dir=tmp_path, sqlite=SQLiteSettings(path=Path("local/credential-key-id")))
    with pytest.raises(ValidationError) as caught:
        Settings(config_file=tmp_path / "local/config.toml", database=database)

    assert startup_diagnostic(caught.value).error is ConfigCode.SQLITE_FILE


@pytest.mark.parametrize("name", ["db/config.toml", "db/credential-key-id", "config.toml.db"])
def test_unrelated_database_names_are_valid(tmp_path: Path, name: str) -> None:
    settings = DatabaseSettings(data_dir=tmp_path, sqlite=SQLiteSettings(path=Path(name)))
    assert settings.url.database == str(tmp_path.resolve() / name)


@pytest.mark.parametrize("link", ["symlink", "dangling_symlink", "hardlink"])
def test_database_must_not_alias_index(tmp_path: Path, link: str) -> None:
    target = tmp_path / "local.db"
    index = tmp_path / "credential-key-id"
    if link != "dangling_symlink":
        index.touch()

    try:
        if link != "hardlink":
            target.symlink_to(index)
        else:
            target.hardlink_to(index)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"当前环境无法创建链接：{exc}")

    settings = DatabaseSettings(data_dir=tmp_path, sqlite=SQLiteSettings(path=Path(target.name)))
    with pytest.raises(ConfigError) as caught:
        _ = settings.url
    assert caught.value.error is ConfigCode.SQLITE_FILE


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except (NotImplementedError, PermissionError) as exc:
        pytest.skip(f"当前环境无法创建符号链接：{exc}")


def test_target_preflight_rechecks_reserved_paths_without_creating_files(tmp_path: Path) -> None:
    root = tmp_path / "state"
    config = root / "custom.toml"
    database = DatabaseSettings(data_dir=root, sqlite=SQLiteSettings(path=Path("local.db")))
    database.validate_target(config_file=config)
    assert not root.exists()

    # 第一次检查后，配置锁文件可能成为指向数据库的符号链接。
    root.mkdir()
    _symlink(root / "custom.toml.lock", Path("local.db"))
    with pytest.raises(ConfigError) as caught:
        database.validate_target(config_file=config)
    assert caught.value.error is ConfigCode.SQLITE_FILE
    assert not (root / "local.db").exists()


@pytest.mark.parametrize("filename", ["config.toml", "config.toml.lock", "custom.toml", "custom.toml.lock"])
def test_custom_target_protects_both_config_names(tmp_path: Path, filename: str) -> None:
    database = DatabaseSettings(data_dir=tmp_path, sqlite=SQLiteSettings(path=Path(filename)))
    with pytest.raises(ConfigError) as caught:
        database.validate_target(config_file=tmp_path / "custom.toml")
    assert caught.value.error is ConfigCode.SQLITE_FILE
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "name",
    [
        "local.db",
        "LOCAL.DB",
        "credential-key-id",
        "local.db/nested.db",
        "LoCaL.Db/nested.db",
        "credential-key-id/nested.db",
    ],
)
def test_dangling_index_reserves_target_and_descendants(tmp_path: Path, name: str) -> None:
    index = tmp_path / "credential-key-id"
    _symlink(index, Path("local.db"))
    settings = DatabaseSettings(data_dir=tmp_path, sqlite=SQLiteSettings(path=Path(name)))

    with pytest.raises(ConfigError) as caught:
        _ = settings.url

    assert caught.value.error is ConfigCode.SQLITE_FILE
    assert index.readlink() == Path("local.db")
    assert not (tmp_path / "local.db").exists()


@pytest.mark.parametrize("name", ["local.db.backup", "LOCAL.DB.backup"])
def test_dangling_index_allows_unrelated_database(tmp_path: Path, name: str) -> None:
    _symlink(tmp_path / "credential-key-id", Path("local.db"))
    settings = DatabaseSettings(data_dir=tmp_path, sqlite=SQLiteSettings(path=Path(name)))

    assert settings.url.database == str(tmp_path.resolve() / name)
    assert not (tmp_path / name).exists()


def test_dangling_custom_config_lock_reserves_database_path(tmp_path: Path) -> None:
    target = tmp_path / "local.db"
    _symlink(tmp_path / "custom.toml.lock", target)

    with pytest.raises(ValidationError) as caught:
        Settings(config_file=tmp_path / "custom.toml", database={"sqlite": {"path": target.name}})

    assert startup_diagnostic(caught.value) == StartupDiagnostic(
        ConfigCode.SQLITE_FILE, field="database.sqlite.path", error_count=1
    )
    assert not target.exists()


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("sqlite", "timeout_seconds", "true"),
        ("sqlite", "timeout_seconds", '"12"'),
        ("postgresql", "port", "true"),
        ("postgresql", "port", '"5432"'),
        ("postgresql", "port", "5432.0"),
        ("postgresql", "connect_timeout_seconds", "true"),
        ("postgresql", "pool_size", "true"),
        ("postgresql", "max_overflow", "false"),
        ("postgresql", "pool_pre_ping", "1"),
        ("postgresql", "pool_pre_ping", '"true"'),
    ],
)
def test_database_rejects_implicit_toml_conversions(tmp_path: Path, section: str, key: str, value: str) -> None:
    path = tmp_path / "config.toml"
    text = f"[database.{section}]\n{key} = {value}\n"
    if section == "postgresql":
        text += 'database = "example"\nschema_name = "public"\nusername = "demo"\n'

    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValidationError) as caught:
        Settings(config_file=path)

    assert startup_diagnostic(caught.value) == StartupDiagnostic(
        ConfigCode.INVALID, field=f"database.{section}.{key}", error_count=1
    )


def test_integer_and_fractional_timeouts_are_valid(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        "[database.sqlite]\ntimeout_seconds = 5\n"
        '[database.postgresql]\ndatabase = "example"\nschema_name = "public"\nusername = "demo"\n'
        "connect_timeout_seconds = 0.5\npool_pre_ping = false\n",
        encoding="utf-8",
    )

    database = Settings(config_file=path).database
    assert database.sqlite.timeout_seconds == 5.0
    assert database.postgresql is not None
    assert database.postgresql.connect_timeout_seconds == 0.5
    assert database.postgresql.pool_pre_ping is False


def test_postgresql_does_not_use_inactive_sqlite_path(tmp_path: Path) -> None:
    path = tmp_path / "custom.toml"
    path.write_text(
        '[database]\ndriver = "postgresql"\n'
        '[database.sqlite]\npath = "custom.toml"\n'
        '[database.postgresql]\ndatabase = "example"\nschema_name = "public"\nusername = "demo"\n',
        encoding="utf-8",
    )

    assert Settings(config_file=path).database.url.drivername == "postgresql+asyncpg"
