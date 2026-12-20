"""在业务服务启动前核对数据库记录的 Alembic 迁移版本。"""

import asyncio
from pathlib import Path

from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.engine import Connection

from app.storage.database import Database
from app.storage.errors import DatabaseSchemaError, DatabaseSetupError


def _load_expected_head() -> str:
    """从随应用发布的迁移脚本中读取唯一的目标版本。"""
    try:
        directory = Path(__file__).resolve().with_name("migrations")
        heads = ScriptDirectory(directory).get_heads()
    except Exception as exc:
        # Alembic 会加载版本模块，文件读取和模块执行都可能失败。
        raise DatabaseSetupError("无法加载应用的迁移脚本") from exc

    if not heads:
        raise DatabaseSetupError("应用缺少迁移版本，请检查安装包中的迁移脚本")

    if len(heads) != 1:
        raise DatabaseSetupError("应用存在多个迁移头，请检查迁移历史")

    return heads[0]


def _read_database_heads(connection: Connection) -> tuple[str, ...]:
    """读取当前连接可见的迁移版本，版本表不存在或为空时返回空元组。"""
    return MigrationContext.configure(connection).get_current_heads()


async def check_schema_version(database: Database) -> None:
    """检查数据库是否处于应用要求的版本，检查期间不建表、不执行迁移。"""
    # 先在线程中加载本地脚本，避免读取文件时阻塞事件循环或占用数据库连接。
    expected = await asyncio.to_thread(_load_expected_head)

    async with database.transaction() as session:
        connection = await session.connection()
        current = await connection.run_sync(_read_database_heads)

    if not current:
        raise DatabaseSchemaError("数据库没有迁移版本记录，请核对目标数据库和初始化状态")

    if len(current) != 1:
        raise DatabaseSchemaError("数据库记录了多个迁移版本，请检查迁移历史")

    if current[0] != expected:
        raise DatabaseSchemaError(f"数据库迁移版本与应用不匹配，应用要求的版本为 {expected}")
