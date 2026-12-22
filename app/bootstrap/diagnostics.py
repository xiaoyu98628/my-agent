"""生成启动诊断，仅保留固定错误码、受信字段路径和数字位置。"""

from dataclasses import dataclass
from tomllib import TOMLDecodeError

from pydantic import ValidationError

from app.config.app import AppSettings
from app.config.codes import ConfigCode
from app.config.database import (
    DatabaseSettings,
    PostgreSQLSettings,
    SQLiteSettings,
)
from app.config.errors import ConfigError
from app.config.logging import LoggingSettings
from app.errors.base import AppError
from app.errors.codes import ErrorCode
from app.runtime.codes import RuntimeCode


@dataclass(frozen=True, slots=True)
class StartupDiagnostic:
    """传递给日志格式化器的受控数据，不保存异常对象。"""

    error: ErrorCode
    field: str | None = None
    error_count: int | None = None
    line: int | None = None
    column: int | None = None


_CONFIG_FIELDS = {
    ConfigCode.RELATIVE_FILE: "config_file",
    ConfigCode.CONFIG_FILE: "config_file",
    ConfigCode.DATA_DIR: "database.data_dir",
    ConfigCode.RELATIVE_ROOT: "database.data_dir",
    ConfigCode.SQLITE_RELATIVE: "database.sqlite.path",
    ConfigCode.SQLITE_FILE: "database.sqlite.path",
    ConfigCode.SQLITE_LOCATION: "database.sqlite.path",
    ConfigCode.POSTGRESQL: "database.postgresql",
    ConfigCode.SCHEMA: "database.postgresql.schema_name",
}


_SECTIONS = {
    ("app",): AppSettings,
    ("logging",): LoggingSettings,
    ("database",): DatabaseSettings,
    ("database", "sqlite"): SQLiteSettings,
    ("database", "postgresql"): PostgreSQLSettings,
}


_FIELDS: dict[tuple[str | int, ...], str] = {path: ".".join(path) for path in _SECTIONS}


for _path, _model in _SECTIONS.items():
    for _key in _model.model_fields:
        _FIELDS[(*_path, _key)] = ".".join((*_path, _key))


_FIELDS["database", "path"] = "database.path"


_VALIDATION = {
    "missing": ConfigCode.MISSING,
    "extra_forbidden": ConfigCode.EXTRA,
    "int_type": ConfigCode.INTEGER,
    "int_parsing": ConfigCode.INTEGER,
    "int_from_float": ConfigCode.INTEGER,
    "float_type": ConfigCode.NUMBER,
    "float_parsing": ConfigCode.NUMBER,
    "finite_number": ConfigCode.NUMBER,
    "bool_type": ConfigCode.BOOLEAN,
    "bool_parsing": ConfigCode.BOOLEAN,
    "string_type": ConfigCode.STRING,
    "string_too_short": ConfigCode.TOO_SHORT,
    "string_pattern_mismatch": ConfigCode.FORMAT,
    "greater_than": ConfigCode.RANGE,
    "greater_than_equal": ConfigCode.RANGE,
    "less_than_equal": ConfigCode.RANGE,
    "path_type": ConfigCode.STRING,
    "model_type": ConfigCode.TABLE,
}


_SPECIAL = {
    (
        "database.path",
        "extra_forbidden",
    ): ConfigCode.MISPLACED_PATH,
    (
        "database.postgresql.port",
        "greater_than_equal",
    ): ConfigCode.PORT,
    (
        "database.postgresql.port",
        "less_than_equal",
    ): ConfigCode.PORT,
    (
        "database.driver",
        "literal_error",
    ): ConfigCode.DRIVER,
    (
        "logging.level",
        "literal_error",
    ): ConfigCode.LOG_LEVEL,
    (
        "database.postgresql.password",
        "too_short",
    ): ConfigCode.TOO_SHORT,
}


def _validation(exc: ValidationError) -> StartupDiagnostic:
    # 只识别 ctx.error 中的配置异常。
    # 禁止转发完整 ctx、msg 或输入值。
    issues = exc.errors(
        include_input=False,
        include_url=False,
        include_context=True,
    )

    if not issues:
        return StartupDiagnostic(ConfigCode.INVALID)

    first = issues[0]

    original = first.get("ctx", {}).get("error")

    if isinstance(original, ConfigError):
        code = original.error

        return StartupDiagnostic(
            code,
            field=_CONFIG_FIELDS.get(code),
            error_count=len(issues),
        )

    loc = first["loc"]
    kind = first["type"]

    # 未知字段名也可能包含敏感数据，只允许已知路径。
    field = _FIELDS.get(loc)

    code = _SPECIAL.get(
        (field or "", kind),
        _VALIDATION.get(kind, ConfigCode.INVALID),
    )

    if field is None and loc[:-1] in _SECTIONS:
        field = _FIELDS[loc[:-1]] + ".<unknown>"

    return StartupDiagnostic(
        code,
        field=field,
        error_count=len(issues),
    )


def startup_diagnostic(exc: BaseException) -> StartupDiagnostic:
    """提取诊断信息，忽略异常详情、动态参数和原始错误正文。"""
    match exc:
        case ConfigError():
            return StartupDiagnostic(
                exc.error,
                field=_CONFIG_FIELDS.get(exc.error),
            )

        case AppError():
            return StartupDiagnostic(exc.error)

        case ValidationError():
            return _validation(exc)

        case TOMLDecodeError():
            return StartupDiagnostic(
                RuntimeCode.SYNTAX,
                line=exc.lineno,
                column=exc.colno,
            )

        case UnicodeDecodeError():
            return StartupDiagnostic(RuntimeCode.ENCODING)

        case PermissionError():
            return StartupDiagnostic(RuntimeCode.PERMISSION)

        case TimeoutError():
            return StartupDiagnostic(RuntimeCode.TIMEOUT)

        case OSError():
            return StartupDiagnostic(RuntimeCode.IO)

        case _:
            return StartupDiagnostic(RuntimeCode.UNKNOWN)
