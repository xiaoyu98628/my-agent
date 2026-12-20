"""验证按表拆分时的 schema 边界、回退顺序及不支持的操作。"""

import pytest
from alembic.operations import ops
from alembic.runtime.migration import MigrationContext
from alembic.util import CommandError
from sqlalchemy import Column, Integer

from app.storage.migrations.revisions import split_by_table


def _script(*changes: ops.MigrateOperation) -> ops.MigrationScript:
    return ops.MigrationScript(
        "original",
        ops.UpgradeOps(ops=list(changes)),
        ops.DowngradeOps(ops=[]),
        head="previous",
        imports={"import sqlalchemy as sa"},
        message="catalog",
    )


def test_same_table_name_in_distinct_schemas_keeps_order_and_reverse_operations() -> None:
    table = ops.CreateTableOp("items", [Column("id", Integer)], schema="main")
    index = ops.CreateIndexOp("ix_items_id", "items", ["id"], schema="main")
    modify = ops.ModifyTableOps("items", [index], schema="main")
    archive = ops.CreateTableOp("items", [Column("id", Integer)], schema="archive")
    original = _script(table, modify, archive)
    directives = [original]

    split_by_table(MigrationContext.configure(dialect_name="postgresql"), (), directives)

    first, second = directives
    assert first.head == "previous"
    assert first.rev_id and second.rev_id and first.rev_id != second.rev_id
    assert second.head == first.rev_id
    assert first.message == "create main.items - catalog"
    assert second.message == "create archive.items - catalog"
    assert first.imports == second.imports == original.imports
    assert first.upgrade_ops_list[0].ops == [table, modify]
    assert second.upgrade_ops_list[0].ops == [archive]
    remove_index, drop_table = first.downgrade_ops_list[0].ops
    assert isinstance(remove_index, ops.ModifyTableOps)
    assert isinstance(remove_index.ops[0], ops.DropIndexOp)
    assert isinstance(drop_table, ops.DropTableOp)


def test_interleaved_tables_are_not_reordered() -> None:
    original = _script(
        ops.CreateTableOp("alpha", []),
        ops.CreateTableOp("beta", []),
        ops.ModifyTableOps("alpha", [ops.AddColumnOp("alpha", Column("value", Integer))]),
    )
    directives = [original]
    with pytest.raises(CommandError, match="交错"):
        split_by_table(MigrationContext.configure(dialect_name="sqlite"), (), directives)
    assert directives == [original]


def test_unassigned_sql_is_not_silently_discarded() -> None:
    original = _script(ops.CreateTableOp("alpha", []), ops.ExecuteSQLOp("SELECT 1"))
    directives = [original]
    with pytest.raises(CommandError, match="ExecuteSQLOp"):
        split_by_table(MigrationContext.configure(dialect_name="postgresql"), (), directives)
    assert directives == [original]
