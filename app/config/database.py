"""定义数据库连接配置和后端选择规则。"""

from pathlib import Path
from typing import Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from sqlalchemy import URL

from app.config.base import ConfigModel
from app.runtime import paths


class SQLiteSettings(ConfigModel):
    """保存 SQLite 文件位置和锁等待时间。"""

    path: Path = Path("my-agent.sqlite3")
    timeout_seconds: float = Field(default=30, gt=0)


class PostgreSQLSettings(ConfigModel):
    """保存 PostgreSQL 连接参数、唯一目标 schema 和连接池配置。"""

    host: str = Field(default="127.0.0.1", min_length=1)
    port: int = Field(default=5432, ge=1, le=65535)

    database: str = Field(min_length=1)
    schema_name: str = Field(strict=True, pattern=r"^[a-z_][a-z0-9_]{0,62}$")
    username: str = Field(min_length=1)
    password: SecretStr | None = Field(default=None, min_length=1)

    connect_timeout_seconds: float = Field(default=10, gt=0)
    pool_size: int = Field(default=5, ge=1)
    max_overflow: int = Field(default=10, ge=0)
    pool_pre_ping: bool = True

    @field_validator("schema_name")
    @classmethod
    def validate_schema_name(cls, value: str) -> str:
        """仅接受单个普通标识符，拒绝系统和临时命名空间。"""
        if value.startswith("pg_") or value == "information_schema":
            raise ValueError("禁止使用 PostgreSQL 系统或临时 schema")
        return value


def _sqlite_path(directory: Path, path: Path) -> Path:
    if not directory.is_absolute():
        raise ValueError("应用数据目录必须是绝对路径")

    if path.anchor or ".." in path.parts:
        raise ValueError("SQLite 路径必须相对于应用数据目录")

    if not path.name.strip() or path.name == ":memory:" or "\x00" in str(path):
        raise ValueError("SQLite 路径必须指定有效的文件名")

    root = directory.resolve()
    target = (root / path).resolve()

    if not target.is_relative_to(root) or target == root or target.is_dir():
        raise ValueError("SQLite 文件必须位于应用数据目录内")

    return target


class DatabaseSettings(ConfigModel):
    """保存后端选择和两种数据库的独立配置。"""

    # 单独构造时使用应用数据目录，读取 TOML 时由 Settings 传入配置文件所在目录。
    data_dir: Path = Field(default_factory=paths.data_dir, exclude=True, repr=False)

    driver: Literal["sqlite", "postgresql"] = "sqlite"

    sqlite: SQLiteSettings = Field(default_factory=SQLiteSettings)
    postgresql: PostgreSQLSettings | None = None

    @model_validator(mode="after")
    def validate_selected_driver(self) -> Self:
        """选择 PostgreSQL 时，在创建配置对象时就检查必填的配置段。"""
        _ = self.selected
        return self

    @property
    def selected(self) -> SQLiteSettings | PostgreSQLSettings:
        """返回当前选中的配置对象。"""
        if self.driver == "sqlite":
            return self.sqlite

        if self.postgresql is None:
            raise ValueError("使用 PostgreSQL 时必须配置 database.postgresql")

        return self.postgresql

    @property
    def url(self) -> URL:
        """生成当前后端的连接地址，不创建目录、引擎或连接。"""
        selected = self.selected

        if isinstance(selected, SQLiteSettings):
            path = _sqlite_path(self.data_dir, selected.path)
            return URL.create("sqlite+aiosqlite", database=str(path))

        return URL.create(
            "postgresql+asyncpg",
            host=selected.host,
            port=selected.port,
            database=selected.database,
            username=selected.username,
            password=selected.password.get_secret_value() if selected.password is not None else None,
        )
