"""为 ORM、迁移和启动测试提供当前表清单和只读的数据库版本检查。"""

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


async def check_schema_version(database: Database) -> None:
    """检查测试库是否已经达到当前迁移版本，不触发自动升级。"""
    history = await load_migration_history()
    async with database.transaction() as session:
        connection = await session.connection()
        version = await connection.run_sync(read_schema_version, history)
        version.require_current()
