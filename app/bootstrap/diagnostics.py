"""生成启动诊断，仅保留固定错误码、受信字段路径和数字位置。"""

from dataclasses import dataclass
from tomllib import TOMLDecodeError
from typing import get_args

from pydantic import BaseModel, ValidationError

from app.config.base import ConfigModel
from app.config.codes import ConfigCode
from app.config.errors import ConfigError
from app.config.settings import Settings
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


type FieldPath = tuple[str | int, ...]


def _nested_config(
    annotation: object,
) -> type[ConfigModel] | None:
    """识别直接配置模型和可空配置模型。"""
    for candidate in (annotation, *get_args(annotation)):
        if isinstance(candidate, type) and issubclass(
            candidate,
            ConfigModel,
        ):
            return candidate

    return None


def _config_paths() -> tuple[
    set[FieldPath],
    dict[FieldPath, str],
]:
    """从受信配置模型生成允许进入诊断日志的字段路径。"""
    sections: set[FieldPath] = set()
    fields: dict[FieldPath, str] = {}

    def visit(
        model: type[BaseModel],
        prefix: tuple[str, ...],
        ancestors: frozenset[type[BaseModel]],
    ) -> None:
        if model in ancestors:
            raise TypeError("启动配置模型不能包含递归引用")

        for name, field in model.model_fields.items():
            if model is Settings and name == "config_file":
                continue

            path = (*prefix, name)
            fields[path] = ".".join(path)

            nested = _nested_config(field.annotation)

            if nested is None:
                continue

            sections.add(path)

            visit(
                nested,
                path,
                ancestors | {model},
            )

    visit(
        Settings,
        (),
        frozenset(),
    )

    # 误将 SQLite 路径写入 database 下时需要专门诊断。
    fields["database", "path"] = "database.path"

    return sections, fields


_SECTIONS, _FIELDS = _config_paths()


_VALIDATION = {
    "missing": ConfigCode.MISSING,
    "extra_forbidden": ConfigCode.EXTRA,
}


_SPECIAL = {
    ("database.path", "extra_forbidden"): ConfigCode.MISPLACED_PATH,
    ("database.postgresql.port", "greater_than_equal"): ConfigCode.PORT,
    ("database.postgresql.port", "less_than_equal"): ConfigCode.PORT,
    ("database.driver", "literal_error"): ConfigCode.DRIVER,
    ("logging.level", "literal_error"): ConfigCode.LOG_LEVEL,
}


def _validation(exc: ValidationError) -> StartupDiagnostic:
    # 只识别 ctx.error 中的配置异常，禁止转发完整 ctx、msg 或输入值。
    issues = exc.errors(include_input=False, include_url=False, include_context=True)

    if not issues:
        return StartupDiagnostic(ConfigCode.INVALID)

    first = issues[0]
    original = first.get("ctx", {}).get("error")

    if isinstance(original, ConfigError):
        return StartupDiagnostic(original.error, field=_CONFIG_FIELDS.get(original.error), error_count=len(issues))

    loc = first["loc"]
    kind = first["type"]

    # 未知字段名也可能包含敏感数据，只允许已知路径。
    field = _FIELDS.get(loc)

    code = _SPECIAL.get((field or "", kind), _VALIDATION.get(kind, ConfigCode.INVALID))

    if field is None and loc[:-1] in _SECTIONS:
        field = _FIELDS[loc[:-1]] + ".<unknown>"

    return StartupDiagnostic(code, field=field, error_count=len(issues))


def startup_diagnostic(exc: BaseException) -> StartupDiagnostic:
    """提取诊断信息，忽略异常详情、原始错误正文。"""
    match exc:
        case ConfigError():
            return StartupDiagnostic(exc.error, field=_CONFIG_FIELDS.get(exc.error))
        case AppError():
            return StartupDiagnostic(exc.error)
        case ValidationError():
            return _validation(exc)
        case TOMLDecodeError():
            return StartupDiagnostic(RuntimeCode.SYNTAX, line=exc.lineno, column=exc.colno)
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
