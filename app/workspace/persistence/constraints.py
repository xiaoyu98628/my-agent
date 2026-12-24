"""识别写入工作区配置时的主目录冲突和分组外键错误。"""

from asyncpg.exceptions import ForeignKeyViolationError, UniqueViolationError

from app.storage.constraints import (
    constraint_driver_error,
    is_sqlite_foreign_key_error,
    is_sqlite_unique_error,
)
from app.storage.errors import DatabaseConstraintError
from app.workspace.codes import WorkspaceCode


def workspace_constraint(
    error: DatabaseConstraintError,
) -> WorkspaceCode | None:
    """仅用于单独写入工作区配置的事务，未知约束保留原始错误。"""
    driver = constraint_driver_error(error)

    # SQLite 不提供外键名。此操作只可能写入一个分组引用。
    if is_sqlite_foreign_key_error(driver):
        return WorkspaceCode.GROUP_NOT_FOUND

    if is_sqlite_unique_error(driver, columns=("workspaces.root_path",)):
        return WorkspaceCode.ROOT_IN_USE

    if getattr(driver, "table_name", None) != "workspaces":
        return None

    name = getattr(driver, "constraint_name", None)

    if isinstance(driver, ForeignKeyViolationError) and name == "fk_workspaces_group_id_workspace_groups_id":
        return WorkspaceCode.GROUP_NOT_FOUND

    if isinstance(driver, UniqueViolationError) and name == "uq_workspaces_root_path":
        return WorkspaceCode.ROOT_IN_USE

    return None
