"""定义运行环境及启动文件错误码。"""

from app.errors.codes import ErrorCode
from app.errors.kinds import ErrorKind


class RuntimeCode(ErrorCode):
    """定义运行环境、启动文件和进程异常的固定诊断信息。"""

    INVALID_PROJECT = (
        "runtime.invalid_project_table",
        ErrorKind.INVALID_ARGUMENT,
        "pyproject.toml 中的 project 必须是表",
    )

    RELATIVE_DIR = (
        "runtime.relative_data_dir",
        ErrorKind.INVALID_ARGUMENT,
        "应用数据目录必须是绝对路径",
    )

    HOME = (
        "runtime.home_unavailable",
        ErrorKind.FAILED_PRECONDITION,
        "无法确定当前用户的主目录",
    )

    SYNTAX = (
        "toml.syntax",
        ErrorKind.INVALID_ARGUMENT,
        "TOML 语法错误",
    )

    ENCODING = (
        "toml.encoding",
        ErrorKind.INVALID_ARGUMENT,
        "请检查 TOML 文件是否使用 UTF-8 编码",
    )

    PERMISSION = (
        "file.permission",
        ErrorKind.PERMISSION_DENIED,
        "没有权限访问启动文件或目录",
    )

    TIMEOUT = (
        "file.timeout",
        ErrorKind.TIMEOUT,
        "访问启动文件或等待文件锁超时",
    )

    IO = (
        "file.io",
        ErrorKind.UNAVAILABLE,
        "无法访问启动文件或目录",
    )

    UNKNOWN = (
        "startup.failed",
        ErrorKind.INTERNAL,
        "启动失败，未能识别具体原因",
    )

    UNEXPECTED = (
        "runtime.unexpected_error",
        ErrorKind.INTERNAL,
        "应用发生未预期的内部错误",
    )
