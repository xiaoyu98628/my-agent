"""定义工作区服务的公开异常。"""

from app.errors.base import AppError
from app.workspace.codes import WorkspaceCode


class WorkspaceError(AppError[WorkspaceCode], RuntimeError):
    """工作区或分组操作失败。"""

    code_type = WorkspaceCode


class WorkspaceValidationError(WorkspaceError, ValueError):
    """工作区配置或操作参数无效。"""
