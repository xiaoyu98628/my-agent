"""识别写入工作区时的主目录冲突和分组外键错误。"""

import sqlite3

from asyncpg.exceptions import ForeignKeyViolationError, UniqueViolationError
from sqlalchemy.exc import IntegrityError

from app.storage.errors import DatabaseConstraintError
from app.workspace.codes import WorkspaceCode


def workspace_constraint(error: DatabaseConstraintError) -> WorkspaceCode | None:
    """仅在写入工作区配置的事务里调用，保留未知约束错误。"""
    cause = error.__cause__

    if not isinstance(cause, IntegrityError):
        return None

    try:
        driver = cause.driver_exception
    except ValueError:
        return None

    if isinstance(driver, sqlite3.IntegrityError):
        code = getattr(driver, "sqlite_errorcode", None)

        if code == sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY:
            return WorkspaceCode.GROUP_NOT_FOUND

        if code == sqlite3.SQLITE_CONSTRAINT_UNIQUE and driver.args == (
            "UNIQUE constraint failed: workspaces.root_path",
        ):
            return WorkspaceCode.ROOT_IN_USE

    if getattr(driver, "table_name", None) == "workspaces":
        name = getattr(driver, "constraint_name", None)

        if isinstance(driver, ForeignKeyViolationError) and name == "fk_workspaces_group_id_workspace_groups_id":
            return WorkspaceCode.GROUP_NOT_FOUND

        if isinstance(driver, UniqueViolationError) and name == "uq_workspaces_root_path":
            return WorkspaceCode.ROOT_IN_USE

    return None
