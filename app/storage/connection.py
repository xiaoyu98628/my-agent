"""根据已选数据库配置构建运行和迁移共用的连接地址。"""

from pathlib import Path

from sqlalchemy import URL

from app.config.database import DatabaseSettings, SQLiteSettings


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


def build_database_url(database: DatabaseSettings, *, data_dir: Path) -> URL:
    """解析连接地址，不创建文件、目录、引擎或数据库连接。"""
    selected = database.selected

    if isinstance(selected, SQLiteSettings):
        path = _sqlite_path(data_dir, selected.path)

        return URL.create(
            drivername="sqlite+aiosqlite",
            database=str(path),
        )

    return URL.create(
        drivername="postgresql+asyncpg",
        host=selected.host,
        port=selected.port,
        database=selected.database,
        username=selected.username,
        password=selected.password.get_secret_value() if selected.password is not None else None,
    )
