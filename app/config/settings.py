"""聚合应用配置，仅从指定的 TOML 文件加载业务字段。"""

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict, TomlConfigSettingsSource

from app.config.app import AppSettings
from app.config.base import BASE_MODEL_CONFIG
from app.config.database import DatabaseSettings
from app.config.logging import LoggingSettings


class Settings(BaseSettings):
    """保存启动时加载的配置快照。"""

    model_config = SettingsConfigDict(**BASE_MODEL_CONFIG)

    config_file: Path = Field(exclude=True, repr=False)
    app: AppSettings = Field(default_factory=AppSettings)
    database: DatabaseSettings = Field(default_factory=DatabaseSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """配置文件位置由启动层提供，禁用环境变量等其他来源。"""
        path = init_settings().get("config_file")

        if path is None:
            raise ValueError("缺少配置文件路径")

        source = TomlConfigSettingsSource(
            settings_cls,
            toml_file=path,
        )

        if "config_file" in source():
            raise ValueError("TOML 中不能指定 config_file")

        return init_settings, source
