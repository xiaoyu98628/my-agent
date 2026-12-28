"""为 ORM、迁移和启动测试提供表清单、外键和数据库版本检查。"""

from sqlalchemy import MetaData
from sqlalchemy.engine import Inspector

from app.storage.database import Database
from app.storage.schema import load_migration_history, read_schema_version

# 按当前模型依赖排序，与已发布迁移的固定历史顺序分别维护。
ORM_TABLES = (
    "credentials",
    "workspace_groups",
    "model_providers",
    "workspaces",
    "conversations",
    "models",
    "conversation_entries",
)


def check_foreign_keys(inspector: Inspector, metadata: MetaData) -> None:
    """逐列核对 ORM 和迁移建表后的外键，不依赖数据库返回多个约束的顺序。"""
    expected = {
        "model_providers": {"credential_id": ("credentials", "RESTRICT")},
        "models": {"provider_id": ("model_providers", "RESTRICT")},
        "workspaces": {"group_id": ("workspace_groups", "SET NULL")},
        "conversations": {
            "workspace_id": ("workspaces", "RESTRICT"),
            "parent_conversation_id": ("conversations", "SET NULL"),
        },
        "conversation_entries": {"conversation_id": ("conversations", "RESTRICT")},
    }
    for table in ORM_TABLES:
        targets = expected.get(table, {})
        keys = inspector.get_foreign_keys(table)
        declared = metadata.tables[table].foreign_key_constraints
        assert len(keys) == len(declared) == len(targets)
        assert {key["name"] for key in keys} == {constraint.name for constraint in declared}
        assert {tuple(key["constrained_columns"]) for key in keys} == {(column,) for column in targets}
        for key in keys:
            (column,) = key["constrained_columns"]
            parent, on_delete = targets[column]
            assert key["name"] == f"fk_{table}_{column}_{parent}_id"
            assert key["referred_table"] == parent
            assert key["referred_columns"] == ["id"]
            assert key.get("options", {}).get("ondelete") == on_delete


async def check_schema_version(database: Database) -> None:
    """检查测试库是否已经达到当前迁移版本，不触发自动升级。"""
    history = await load_migration_history()
    async with database.transaction() as session:
        connection = await session.connection()
        version = await connection.run_sync(read_schema_version, history)
        version.require_current()
