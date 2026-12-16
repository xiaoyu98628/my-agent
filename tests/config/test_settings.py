"""验证模型默认值、配置校验和数据库选择。"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config.loader import load_settings


def test_defaults_match_template(tmp_path: Path) -> None:
    generated = load_settings(tmp_path / "generated.toml")
    empty = tmp_path / "empty.toml"
    empty.write_bytes(b"")

    defaults = load_settings(empty)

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
        load_settings(path)


@pytest.mark.parametrize("level", ["DEBUG", "INFO", "WARNING", "ERROR"])
def test_logging_level(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(f'[logging]\nlevel = "{level}"', encoding="utf-8")
    monkeypatch.setenv("LOGGING", '{"level":"TRACE"}')

    assert load_settings(path).logging.level == level


def test_cannot_redirect_config(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('config_file = "other.toml"', encoding="utf-8")

    with pytest.raises(ValueError, match="TOML 中不能指定 config_file"):
        load_settings(path)


def test_postgresql_selection(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[database]\ndriver = "postgresql"\n[database.postgresql]\ndatabase = "test_db"\nusername = "test_user"\n',
        encoding="utf-8",
    )

    database = load_settings(path).database

    assert database.postgresql is not None
    assert database.selected == database.postgresql
    assert database.postgresql.database == "test_db"
