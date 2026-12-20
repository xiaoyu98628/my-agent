"""一次读取整份 TOML，由嵌套模型校验各配置段。"""

import tomllib
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, InitSettingsSource, PydanticBaseSettingsSource, SettingsConfigDict

from app.config.app import AppSettings
from app.config.base import BASE_MODEL_CONFIG
from app.config.database import DatabaseSettings
from app.config.logging import LoggingSettings
from app.runtime.paths import default_config_file


class Settings(BaseSettings):
    """保存本次启动的配置快照，读取配置不创建文件。"""

    model_config = SettingsConfigDict(**BASE_MODEL_CONFIG, case_sensitive=True)

    config_file: Path = Field(exclude=True, repr=False)
    app: AppSettings = Field(default_factory=AppSettings)
    database: DatabaseSettings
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
        """构造参数优先于 TOML，配置文件所在目录决定 SQLite 路径基准。"""
        args = init_settings()
        path = Path(args["config_file"]) if "config_file" in args else default_config_file()
        if not path.is_absolute():
            raise ValueError("配置文件必须使用绝对路径")

        try:
            with path.open("rb") as file:
                values = tomllib.load(file)
        except FileNotFoundError:
            if path.is_symlink():
                raise
            values = {}

        if "config_file" in values:
            raise ValueError("TOML 中不能指定 config_file")

        # 只为 SQLite 补充路径基准，其余嵌套字段交给 Pydantic。
        database = values.setdefault("database", {})
        if isinstance(database, dict):
            if "data_dir" in database:
                raise ValueError("TOML 中不能指定 database.data_dir")
            database["data_dir"] = path.parent

        return init_settings, InitSettingsSource(settings_cls, {"config_file": path, **values})
