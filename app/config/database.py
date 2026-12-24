"""定义数据库连接配置和后端选择规则。"""

from pathlib import Path
from typing import Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from sqlalchemy import URL

from app.config.base import ConfigModel
from app.config.codes import ConfigCode
from app.config.errors import ConfigError
from app.runtime import paths


class SQLiteSettings(ConfigModel):
    """保存 SQLite 文件位置和锁等待时间。"""

    path: Path = Path("my-agent.sqlite3")
    timeout_seconds: float = Field(default=30, gt=0, strict=True)


class PostgreSQLSettings(ConfigModel):
    """保存 PostgreSQL 连接参数、唯一目标 schema 和连接池配置。"""

    host: str = Field(default="127.0.0.1", min_length=1)
    port: int = Field(default=5432, ge=1, le=65535, strict=True)

    database: str = Field(min_length=1)
    schema_name: str = Field(
        strict=True,
        pattern=r"^[a-z_][a-z0-9_]{0,62}$",
    )

    username: str = Field(min_length=1)
    password: SecretStr | None = Field(default=None, min_length=1)

    connect_timeout_seconds: float = Field(default=10, gt=0, strict=True)
    pool_size: int = Field(default=5, ge=1, strict=True)
    max_overflow: int = Field(default=10, ge=0, strict=True)
    pool_pre_ping: bool = Field(default=True, strict=True)

    @field_validator("schema_name")
    @classmethod
    def validate_schema_name(cls, value: str) -> str:
        """仅接受单个普通标识符，拒绝系统和临时命名空间。"""
        if value.startswith("pg_") or value == "information_schema":
            raise ConfigError(ConfigCode.SCHEMA)

        return value


def _sqlite_path(
    directory: Path,
    path: Path,
    *,
    config_file: Path | None = None,
) -> Path:
    if not directory.is_absolute():
        raise ConfigError(ConfigCode.RELATIVE_ROOT)

    if path.anchor or ".." in path.parts:
        raise ConfigError(ConfigCode.SQLITE_RELATIVE)

    if not path.name.strip() or path.name == ":memory:" or "\x00" in str(path):
        raise ConfigError(ConfigCode.SQLITE_FILE)

    root = directory.resolve()
    target = (root / path).resolve()

    if not target.is_relative_to(root) or target == root or target.is_dir():
        raise ConfigError(ConfigCode.SQLITE_LOCATION)

    default_file = root / paths.CONFIG_FILENAME

    if paths.is_reserved_path(target, default_file):
        raise ConfigError(ConfigCode.SQLITE_FILE)

    if config_file is not None and config_file != default_file and paths.is_reserved_path(target, config_file):
        raise ConfigError(ConfigCode.SQLITE_FILE)

    return target


class DatabaseSettings(ConfigModel):
    """保存后端选择和两种数据库的独立配置。"""

    data_dir: Path = Field(
        default_factory=paths.data_dir,
        exclude=True,
        repr=False,
    )

    driver: Literal["sqlite", "postgresql"] = "sqlite"

    sqlite: SQLiteSettings = Field(default_factory=SQLiteSettings)
    postgresql: PostgreSQLSettings | None = None

    @model_validator(mode="after")
    def validate_selected_driver(self) -> Self:
        """选择 PostgreSQL 时，在创建配置对象时检查必填配置段。"""
        if self.driver == "postgresql":
            self._require_postgresql()

        return self

    def _require_postgresql(self) -> PostgreSQLSettings:
        if self.postgresql is None:
            raise ConfigError(ConfigCode.POSTGRESQL)

        return self.postgresql

    @property
    def selected(self) -> SQLiteSettings | PostgreSQLSettings:
        """返回当前选中的配置对象。"""
        if self.driver == "sqlite":
            return self.sqlite

        return self._require_postgresql()

    def validate_target(self, *, config_file: Path) -> None:
        """预检当前数据库目标，不建目录、不创建连接，也不缓存解析结果。"""
        selected = self.selected

        if isinstance(selected, SQLiteSettings):
            _sqlite_path(
                self.data_dir,
                selected.path,
                config_file=config_file,
            )

    @property
    def url(self) -> URL:
        """生成当前后端的连接地址，不创建目录、引擎或连接。"""
        selected = self.selected

        if isinstance(selected, SQLiteSettings):
            path = _sqlite_path(self.data_dir, selected.path)

            return URL.create(
                "sqlite+aiosqlite",
                database=str(path),
            )

        password = selected.password

        return URL.create(
            "postgresql+asyncpg",
            host=selected.host,
            port=selected.port,
            database=selected.database,
            username=selected.username,
            password=password.get_secret_value() if password is not None else None,
        )
