"""装配各入口共用的启动依赖。"""

from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Literal

from app.config.database import DatabaseSettings
from app.config.loader import ensure_config_file
from app.config.settings import Settings
from app.runtime.paths import default_config_file
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseError
from app.storage.migration import ensure_database_schema

type StartupStage = Literal["data_dir", "config", "database_open", "database_schema"]


class StartupError(Exception):
    """标识启动失败的阶段，底层原因通过异常链保留。"""

    def __init__(self, stage: StartupStage) -> None:
        self.stage = stage
        super().__init__(f"应用启动失败（{stage}）")


def load_startup_settings() -> Settings:
    """确定数据目录并加载配置，将已知失败转换为启动异常。"""
    try:
        path = default_config_file()
    except (OSError, ValueError, RuntimeError) as exc:
        raise StartupError("data_dir") from exc

    try:
        ensure_config_file(path)
        settings = Settings(config_file=path)

        # 提前校验 SQLite 路径，此时尚未打开数据库。
        _ = settings.database.url
        return settings
    except (OSError, ValueError) as exc:
        raise StartupError("config") from exc


@asynccontextmanager
async def open_application_database(
    settings: DatabaseSettings,
) -> AsyncGenerator[Database]:
    """在交出数据库前完成连接检查和自动迁移，退出时释放连接池。"""
    async with AsyncExitStack() as stack:
        try:
            database = await stack.enter_async_context(open_database(settings))
        except DatabaseError as exc:
            raise StartupError("database_open") from exc

        try:
            await ensure_database_schema(database)
        except DatabaseError as exc:
            raise StartupError("database_schema") from exc

        # 迁移事务已提交。调用方的业务异常不属于启动失败。
        yield database
