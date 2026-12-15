from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict, PydanticBaseSettingsSource, TomlConfigSettingsSource

from app.config.app import AppSettings
from app.config.base import BASE_MODEL_CONFIG
from app.config.database import DatabaseSettings


class Settings(BaseSettings):
    """通过 load_settings() 创建完整启动配置。"""

    model_config = SettingsConfigDict(
        **BASE_MODEL_CONFIG,
        env_prefix="AGENT_",
        env_nested_delimiter="__",
        cli_parse_args=False,
    )

    config_file: Path = Field(
        default=Path("config.yaml"),
        exclude=True,
        repr=False,
    )

    app: AppSettings = Field(
        default_factory=AppSettings
    )

    database: DatabaseSettings = Field(
        default_factory=DatabaseSettings
    )


    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """显式参数优先于环境变量，环境变量优先于 TOML。"""
        file_path = init_settings().get("config_file")

        if file_path is None:
            file_path = env_settings().get(
                "config_file",
                "config.toml",
            )

        return (
            init_settings,
            env_settings,
            TomlConfigSettingsSource(
                settings_cls,
                toml_file=file_path,
            ),
        )