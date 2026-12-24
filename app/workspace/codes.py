"""定义工作区和分组的错误码。"""

from app.errors.codes import ErrorCode
from app.errors.kinds import ErrorKind


class WorkspaceCode(ErrorCode):
    """工作区配置、引用和并发变更错误。"""

    INVALID = "workspace.invalid", ErrorKind.INVALID_ARGUMENT, "工作区参数无效"
    PATH = "workspace.path", ErrorKind.INVALID_ARGUMENT, "目录无效、不可访问或重复"
    NOT_FOUND = "workspace.not_found", ErrorKind.NOT_FOUND, "工作区不存在"
    GROUP_NOT_FOUND = "workspace.group_not_found", ErrorKind.NOT_FOUND, "工作区分组不存在"
    ROOT_IN_USE = "workspace.root_in_use", ErrorKind.CONFLICT, "主目录已被占用，请检查已有项目和回收站"
    CONFLICT = "workspace.conflict", ErrorKind.CONFLICT, "记录版本或状态已变化，请刷新后重试"
