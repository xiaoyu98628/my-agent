"""加载启动配置，装配并管理各入口共用的应用依赖。"""

from collections.abc import AsyncGenerator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Literal

import httpx

from app.bootstrap.application import Application
from app.bootstrap.model_registry import load_model_metadata
from app.config.database import DatabaseSettings
from app.config.loader import ensure_config_file
from app.config.settings import Settings
from app.credentials.cipher import CredentialCipher
from app.credentials.key_store import SystemKeyStore
from app.credentials.service import CredentialService
from app.inference.client import ModelClient
from app.model_provider.model_service import ModelService
from app.model_provider.provider_service import ProviderService
from app.runtime.paths import default_config_file
from app.runtime.resources import (
    open_in_thread,
    preserve_primary_error,
)
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseError
from app.storage.migration import ensure_database_schema
from app.workspace.service import WorkspaceService

type StartupStage = Literal[
    "data_dir",
    "config",
    "database_open",
    "database_schema",
]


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
        settings.database.validate_target(config_file=path)

        return settings

    except (OSError, ValueError) as exc:
        raise StartupError("config") from exc


@asynccontextmanager
async def open_application_database(
    settings: DatabaseSettings,
) -> AsyncGenerator[Database]:
    """在交出数据库前完成连接检查和自动迁移，退出时释放连接池。"""
    # 数据库已是最新版本时会跳过迁移，仍需加载全部模型以识别外键引用。
    metadata = load_model_metadata()

    async with AsyncExitStack() as stack:
        try:
            database = await stack.enter_async_context(open_database(settings))
        except DatabaseError as exc:
            raise StartupError("database_open") from exc

        try:
            await ensure_database_schema(
                database,
                metadata=metadata,
            )
        except DatabaseError as exc:
            raise StartupError("database_schema") from exc

        # 迁移事务已提交。调用方的业务异常不属于启动失败。
        yield database


@asynccontextmanager
async def open_application(
    settings: Settings,
    *,
    environment: Mapping[str, str],
) -> AsyncGenerator[Application]:
    """装配应用服务，退出时先释放 HTTP 连接池，再释放数据库。"""
    async with open_application_database(settings.database) as database:
        key_store = SystemKeyStore(
            data_dir=settings.config_file.parent,
        )

        cipher = CredentialCipher(key_store)

        credentials = CredentialService(
            database,
            cipher,
            environment=environment,
        )

        providers = ProviderService(database, credentials)
        models = ModelService(database, credentials)

        # TLS 初始化可能读取证书文件，在线程中完成构造。
        # HTTP 连接池属于整个应用，各次推理只持有独立响应。
        async with open_in_thread(
            lambda: httpx.AsyncHTTPTransport(
                trust_env=False,
            ),
            lambda pool: pool.aclose(),
            manage=lambda pool: preserve_primary_error(
                pool,
                name="HTTP 连接池",
            ),
            name="http_pool",
        ) as pool:
            yield Application(
                name=settings.app.name,
                credentials=credentials,
                providers=providers,
                models=models,
                workspaces=WorkspaceService(database),
                inference=ModelClient(models, pool),
            )
