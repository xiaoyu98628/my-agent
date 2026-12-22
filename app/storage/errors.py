"""定义持久化模块对调用方公开的异常。"""

from app.errors.base import AppError
from app.storage.codes import DatabaseCode


class DatabaseError(AppError[DatabaseCode], RuntimeError):
    """数据库资源或操作失败。"""

    code_type = DatabaseCode


class DatabaseSetupError(DatabaseError):
    """无法准备数据库路径、驱动、引擎或迁移脚本。"""


class DatabaseConnectionError(DatabaseError):
    """数据库连接或启动检查失败。"""


class DatabaseSchemaError(DatabaseError):
    """数据库记录的迁移版本不符合当前应用要求。"""


class DatabaseMigrationError(DatabaseError):
    """无法启动或执行数据库迁移。"""


class DatabaseClosedError(DatabaseError):
    """数据库资源关闭后仍尝试开启事务。"""


class DatabaseOperationError(DatabaseError):
    """数据库执行、连接池或事务操作失败。"""


class DatabaseConstraintError(DatabaseOperationError):
    """写入违反数据库完整性约束。"""
