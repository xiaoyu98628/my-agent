"""识别工作区配置写入时的主目录冲突和分组引用错误。"""

from app.storage.constraints import (
    NamedConstraint,
    is_sqlite_foreign_key_error,
    is_sqlite_unique_error,
    named_constraint,
)
from app.storage.errors import DatabaseConstraintError
from app.workspace.codes import WorkspaceCode


def workspace_constraint(
    error: DatabaseConstraintError,
) -> WorkspaceCode | None:
    """仅识别工作区配置写入可能产生的已知约束。"""
    if is_sqlite_foreign_key_error(error):
        return WorkspaceCode.GROUP_NOT_FOUND

    if is_sqlite_unique_error(
        error,
        columns=("workspaces.root_path",),
    ):
        return WorkspaceCode.ROOT_IN_USE

    match named_constraint(error):
        case NamedConstraint(
            kind="foreign_key",
            table="workspaces",
            name="fk_workspaces_group_id_workspace_groups_id",
        ):
            return WorkspaceCode.GROUP_NOT_FOUND

        case NamedConstraint(
            kind="unique",
            table="workspaces",
            name="uq_workspaces_root_path",
        ):
            return WorkspaceCode.ROOT_IN_USE

        case _:
            return None
