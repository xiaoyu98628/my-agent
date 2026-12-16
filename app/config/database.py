"""定义数据库连接配置和后端选择规则。"""

from pathlib import Path
from typing import Literal, Self

from pydantic import Field, SecretStr, model_validator

from app.config.base import ConfigModel


class SQLiteSettings(ConfigModel):
    """保存 SQLite 文件位置和锁等待时间。"""

    path: Path = Path("my-agent.sqlite3")
    timeout_seconds: float = Field(default=30, gt=0)


class PostgreSQLSettings(ConfigModel):
    """保存 PostgreSQL 连接参数和连接池配置。"""

    host: str = Field(default="127.0.0.1", min_length=1)
    port: int = Field(default=5432, ge=1, le=65535)

    database: str = Field(min_length=1)
    username: str = Field(min_length=1)
    password: SecretStr | None = Field(default=None, min_length=1)

    connect_timeout_seconds: float = Field(default=10, gt=0)
    pool_size: int = Field(default=5, ge=1)
    max_overflow: int = Field(default=10, ge=0)
    pool_pre_ping: bool = True

class DatabaseSettings(ConfigModel):
    """保存后端选择和两种数据库的独立配置。"""

    driver: Literal["sqlite", "postgresql"] = "sqlite"

    sqlite: SQLiteSettings = Field(
        default_factory=SQLiteSettings
    )

    postgresql: PostgreSQLSettings | None = None

    @model_validator(mode="after")
    def validate_selected_driver(self) -> Self:
        """选择 PostgreSQL 时要求提供对应配置。"""
        if self.driver == "postgresql" and self.postgresql is None:
            raise ValueError(
                "使用 PostgreSQL 时必须配置 database.postgresql"
            )

        return self

    @property
    def selected(self) -> SQLiteSettings | PostgreSQLSettings:
        """返回当前选中的配置对象。"""
        if self.driver == "sqlite":
            return self.sqlite

        if self.postgresql is None:
            raise ValueError("PostgreSQL 配置缺失")

        return self.postgresql
