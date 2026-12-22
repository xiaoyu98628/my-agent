"""定义运行环境异常，保留原有的捕获语义。"""

from app.errors.base import AppError
from app.runtime.codes import RuntimeCode


class DataDirError(AppError[RuntimeCode], ValueError):
    """数据目录或项目元数据不符合要求。"""

    code_type = RuntimeCode


class HomeDirectoryError(AppError[RuntimeCode], RuntimeError):
    """当前进程无法确定用户主目录。"""

    code_type = RuntimeCode
