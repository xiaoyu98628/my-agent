"""定义配置文件、字段校验及路径错误码。"""

from app.errors.codes import ErrorCode
from app.errors.kinds import ErrorKind


class ConfigCode(ErrorCode):
    """配置错误的固定诊断信息。"""

    INVALID = (
        "config.invalid",
        ErrorKind.INVALID_ARGUMENT,
        "配置项未通过校验",
    )

    RELATIVE_FILE = (
        "config.relative_file",
        ErrorKind.INVALID_ARGUMENT,
        "配置文件必须使用绝对路径",
    )

    CONFIG_FILE = (
        "config.config_file",
        ErrorKind.INVALID_ARGUMENT,
        "TOML 中不能指定 config_file",
    )

    DATA_DIR = (
        "config.data_dir",
        ErrorKind.INVALID_ARGUMENT,
        "TOML 中不能指定 database.data_dir",
    )

    RELATIVE_ROOT = (
        "config.relative_root",
        ErrorKind.INVALID_ARGUMENT,
        "应用数据目录必须是绝对路径",
    )

    SQLITE_RELATIVE = (
        "config.sqlite_relative",
        ErrorKind.INVALID_ARGUMENT,
        "SQLite 路径必须相对于应用数据目录",
    )

    SQLITE_FILE = (
        "config.sqlite_file",
        ErrorKind.INVALID_ARGUMENT,
        "SQLite 路径必须指定有效的文件名",
    )

    SQLITE_LOCATION = (
        "config.sqlite_location",
        ErrorKind.INVALID_ARGUMENT,
        "SQLite 文件必须位于应用数据目录内",
    )

    POSTGRESQL = (
        "config.postgresql",
        ErrorKind.INVALID_ARGUMENT,
        "使用 PostgreSQL 时必须配置 database.postgresql",
    )

    SCHEMA = (
        "config.schema",
        ErrorKind.INVALID_ARGUMENT,
        "禁止使用 PostgreSQL 系统或临时 schema",
    )

    MISPLACED_PATH = (
        "config.misplaced_sqlite_path",
        ErrorKind.INVALID_ARGUMENT,
        "请将 path 放在 [database.sqlite] 下",
    )

    PORT = (
        "config.port",
        ErrorKind.INVALID_ARGUMENT,
        "端口必须在 1 到 65535 之间",
    )

    DRIVER = (
        "config.driver",
        ErrorKind.INVALID_ARGUMENT,
        "数据库驱动仅支持 sqlite 或 postgresql",
    )

    LOG_LEVEL = (
        "config.log_level",
        ErrorKind.INVALID_ARGUMENT,
        "日志级别仅支持 DEBUG、INFO、WARNING 或 ERROR",
    )

    MISSING = (
        "config.missing",
        ErrorKind.INVALID_ARGUMENT,
        "缺少必填配置项",
    )

    EXTRA = (
        "config.extra_forbidden",
        ErrorKind.INVALID_ARGUMENT,
        "存在未知配置项，请检查字段名和所属配置段",
    )

    INTEGER = (
        "config.integer",
        ErrorKind.INVALID_ARGUMENT,
        "配置值必须是整数",
    )

    NUMBER = (
        "config.number",
        ErrorKind.INVALID_ARGUMENT,
        "配置值必须是有限数字",
    )

    BOOLEAN = (
        "config.boolean",
        ErrorKind.INVALID_ARGUMENT,
        "配置值必须是布尔值",
    )

    STRING = (
        "config.string",
        ErrorKind.INVALID_ARGUMENT,
        "配置值必须是字符串",
    )

    TOO_SHORT = (
        "config.too_short",
        ErrorKind.INVALID_ARGUMENT,
        "配置字符串过短",
    )

    FORMAT = (
        "config.format",
        ErrorKind.INVALID_ARGUMENT,
        "配置字符串格式不符合要求",
    )

    RANGE = (
        "config.range",
        ErrorKind.INVALID_ARGUMENT,
        "配置值超出允许范围",
    )

    TABLE = (
        "config.table",
        ErrorKind.INVALID_ARGUMENT,
        "配置段必须是 TOML 表",
    )
