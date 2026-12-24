"""用 asyncpg 的公开字段检查工作区约束映射，不连接外部数据库。"""

import pytest
from asyncpg.exceptions import PostgresError
from sqlalchemy.exc import IntegrityError

from app.storage.codes import DatabaseCode
from app.storage.errors import DatabaseConstraintError
from app.workspace.codes import WorkspaceCode
from app.workspace.persistence.constraints import workspace_constraint

_ROOT = "uq_workspaces_root_path"
_GROUP = "fk_workspaces_group_id_workspace_groups_id"


@pytest.mark.parametrize(
    ("state", "table", "name", "expected"),
    [
        ("23505", "workspaces", _ROOT, WorkspaceCode.ROOT_IN_USE),
        ("23503", "workspaces", _GROUP, WorkspaceCode.GROUP_NOT_FOUND),
        ("23505", "workspaces", "pk_workspaces", None),
        ("23503", "workspaces", "other", None),
        ("23505", "other", _ROOT, None),
        ("23503", "other", _GROUP, None),
        ("23514", "workspaces", _ROOT, None),
    ],
)
def test_workspace_constraint(state: str, table: str, name: str, expected: WorkspaceCode | None) -> None:
    driver = PostgresError.new({"C": state, "M": "constraint violation", "t": table, "n": name})
    error = DatabaseConstraintError(DatabaseCode.CONSTRAINT_VIOLATION)
    error.__cause__ = IntegrityError(None, None, driver)
    assert workspace_constraint(error) is expected
