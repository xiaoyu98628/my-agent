"""验证 PostgreSQL 约束身份匹配和 SQLite 未知约束的传播。"""

from pathlib import Path

import pytest
from asyncpg.exceptions import PostgresError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.bootstrap.build import open_application_database
from app.config.database import DatabaseSettings
from app.storage.codes import DatabaseCode
from app.storage.errors import DatabaseConstraintError
from app.workspace.codes import WorkspaceCode
from app.workspace.persistence.constraints import workspace_constraint
from app.workspace.service import WorkspaceService
from app.workspace.types import WorkspaceInput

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


@pytest.mark.asyncio
async def test_unrelated_sqlite_constraint_is_not_a_group_or_root_error(tmp_path: Path) -> None:
    async with open_application_database(DatabaseSettings(data_dir=tmp_path)) as database:
        service = WorkspaceService(database)
        saved = await service.create(WorkspaceInput(name="原名"))
        async with database.transaction() as session:
            await session.execute(
                text(
                    """CREATE TRIGGER reject_edit BEFORE UPDATE ON workspaces
                       BEGIN SELECT RAISE(ABORT, 'unexpected constraint'); END"""
                )
            )

        with pytest.raises(DatabaseConstraintError) as failed:
            await service.update(saved.id, config=WorkspaceInput(name="修改"), expected_revision=saved.revision)
        assert failed.value.error is DatabaseCode.CONSTRAINT_VIOLATION
        assert isinstance(failed.value.__cause__, IntegrityError)
        assert await service.get(saved.id) == saved
