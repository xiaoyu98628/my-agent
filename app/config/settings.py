"""一次读取整份 TOML，构造参数优先于配置文件和字段默认值。"""

from pathlib import Path
from typing import Self

from pydantic import Field, model_validator
from pydantic_settings import (
    BaseSettings,
    InitSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from app.config.app import AppSettings
from app.config.base import BASE_MODEL_CONFIG
from app.config.codes import ConfigCode
from app.config.database import DatabaseSettings
from app.config.errors import ConfigError
from app.config.loader import read_config_file
from app.config.logging import LoggingSettings
from app.runtime.paths import CONFIG_FILENAME, default_config_file, is_reserved_path


class Settings(BaseSettings):
    """保存一次加载的配置快照，不创建文件或数据库连接。"""

    model_config = SettingsConfigDict(
        **BASE_MODEL_CONFIG,
        case_sensitive=True,
    )

    config_file: Path = Field(
        default_factory=default_config_file,
        exclude=True,
        repr=False,
    )

    app: AppSettings = Field(default_factory=AppSettings)
    database: DatabaseSettings = Field(default_factory=DatabaseSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)

    @model_validator(mode="after")
    def validate_sqlite_path(self) -> Self:
        """自定义配置路径时，额外保护实际配置文件及其所在目录的密钥索引。"""
        database = self.database
        if database.driver != "sqlite" or self.config_file == database.data_dir / CONFIG_FILENAME:
            return self

        target = (database.data_dir / database.sqlite.path).resolve()
        if is_reserved_path(target, self.config_file):
            raise ConfigError(ConfigCode.SQLITE_FILE)

        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """只接收显式构造参数和 TOML，路径信息由程序提供。"""
        args = init_settings()

        path = Path(args["config_file"]) if "config_file" in args else default_config_file()

        values = read_config_file(path)

        if "config_file" in values:
            raise ConfigError(ConfigCode.CONFIG_FILE)

        database = values.get("database")

        if isinstance(database, dict) and "data_dir" in database:
            raise ConfigError(ConfigCode.DATA_DIR)

        runtime = {
            "config_file": path,
            "database": {
                "data_dir": path.parent,
            },
        }

        return (
            init_settings,
            InitSettingsSource(settings_cls, values),
            InitSettingsSource(settings_cls, runtime),
        )
