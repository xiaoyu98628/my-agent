"""验证配置校验、文件异常与数据库内部信息到安全启动诊断的转换。"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.bootstrap.diagnostics import StartupDiagnostic, startup_diagnostic
from app.config.codes import ConfigCode
from app.config.errors import ConfigError
from app.config.settings import Settings
from app.runtime.codes import RuntimeCode
from app.storage.codes import DatabaseCode
from app.storage.errors import DatabaseSchemaError
from app.storage.schema import SchemaVersion

_POSTGRES = '[database.postgresql]\ndatabase="demo"\nusername="demo"\n'


@pytest.mark.parametrize(
    ("content", "code", "field"),
    [
        ('[database]\ndriver="private-marker"', ConfigCode.DRIVER, "database.driver"),
        ("[database.sqlite]\ntimeout_seconds=inf", ConfigCode.INVALID, "database.sqlite.timeout_seconds"),
        ("[database.sqlite]\ntimeout_seconds=0", ConfigCode.INVALID, "database.sqlite.timeout_seconds"),
        ('[app]\nname=""', ConfigCode.INVALID, "app.name"),
        ("[app]\nname=1", ConfigCode.INVALID, "app.name"),
        ('logging="private-marker"', ConfigCode.INVALID, "logging"),
        (_POSTGRES + 'schema_name="public"\npassword=123', ConfigCode.INVALID, "database.postgresql.password"),
        (_POSTGRES + 'schema_name="pg_private"', ConfigCode.SCHEMA, "database.postgresql.schema_name"),
        (_POSTGRES + 'schema_name="private-marker"', ConfigCode.INVALID, "database.postgresql.schema_name"),
        (_POSTGRES + 'schema_name="public"\nport=0', ConfigCode.PORT, "database.postgresql.port"),
        (_POSTGRES + 'schema_name="public"\nport=65536', ConfigCode.PORT, "database.postgresql.port"),
        (_POSTGRES + 'schema_name="public"\nport="private-marker"', ConfigCode.INVALID, "database.postgresql.port"),
        (
            _POSTGRES + 'schema_name="public"\npool_pre_ping="private-marker"',
            ConfigCode.INVALID,
            "database.postgresql.pool_pre_ping",
        ),
        (_POSTGRES + 'schema_name="public"\nprivate-marker="x"', ConfigCode.EXTRA, "database.postgresql.<unknown>"),
    ],
)
def test_validation_uses_only_known_fields_and_fixed_messages(
    tmp_path: Path, content: str, code: ConfigCode, field: str
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValidationError) as caught:
        Settings(config_file=path)
    result = startup_diagnostic(caught.value)
    assert result == StartupDiagnostic(code, field=field, error_count=1)
    assert "private" not in repr(result)


@pytest.mark.parametrize(
    ("content", "code", "field"),
    [
        (_POSTGRES + 'schema_name="public"\npassword=""', ConfigCode.INVALID, "database.postgresql.password"),
        ("[database.sqlite]\npath=123456789", ConfigCode.INVALID, "database.sqlite.path"),
        ('[database]\nsqlite="private-marker"', ConfigCode.INVALID, "database.sqlite"),
    ],
)
def test_invalid_field_does_not_expose_input_or_sibling_values(
    tmp_path: Path, content: str, code: ConfigCode, field: str
) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[app]\nname="private-sibling"\n' + content, encoding="utf-8")
    with pytest.raises(ValidationError) as caught:
        Settings(config_file=path)
    result = startup_diagnostic(caught.value)
    assert result == StartupDiagnostic(code, field=field, error_count=1)
    assert "private" not in repr(result)
    assert "123456789" not in repr(result)


def test_relative_config_path_is_identified_without_printing_it() -> None:
    with pytest.raises(ConfigError) as caught:
        Settings(config_file=Path("private-marker.toml"))
    assert startup_diagnostic(caught.value) == StartupDiagnostic(ConfigCode.RELATIVE_FILE, field="config_file")


def test_revision_detail_is_internal() -> None:
    version = SchemaVersion(current="old", expected="private-revision")
    with pytest.raises(DatabaseSchemaError, match="private-revision") as caught:
        version.require_current()
    result = startup_diagnostic(caught.value)
    assert result == StartupDiagnostic(DatabaseCode.REVISION_MISMATCH)
    assert "private" not in repr(result)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (PermissionError, RuntimeCode.PERMISSION),
        (TimeoutError, RuntimeCode.TIMEOUT),
        (OSError, RuntimeCode.IO),
        (ValueError, RuntimeCode.UNKNOWN),
    ],
)
def test_file_and_unknown_errors_are_sanitized(source: type[Exception], expected: RuntimeCode) -> None:
    result = startup_diagnostic(source("private-marker"))
    assert result == StartupDiagnostic(expected)
    assert "private" not in repr(result)
