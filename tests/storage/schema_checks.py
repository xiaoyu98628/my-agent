"""为迁移和启动测试提供只读的数据库版本检查。"""

from app.storage.database import Database
from app.storage.schema import load_migration_history, read_schema_version


async def check_schema_version(database: Database) -> None:
    """检查测试库是否已经达到当前迁移版本，不触发自动升级。"""
    history = await load_migration_history()
    async with database.transaction() as session:
        connection = await session.connection()
        version = await connection.run_sync(read_schema_version, history)
        version.require_current()
