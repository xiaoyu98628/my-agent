"""只读加载迁移历史、识别数据库版本，并校验启动所需的版本。"""

import asyncio
from dataclasses import dataclass
from pathlib import Path

from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import VARCHAR, MetaData, inspect
from sqlalchemy.engine import Connection

from app.storage.codes import DatabaseCode
from app.storage.database import Database
from app.storage.errors import DatabaseSchemaError, DatabaseSetupError


@dataclass(frozen=True, slots=True)
class MigrationHistory:
    """随应用发布的唯一目标版本及其所有前序版本。"""

    head: str
    ancestors: frozenset[str]


@dataclass(frozen=True, slots=True)
class SchemaVersion:
    """当前版本已在应用迁移链中确认，None 仅表示没有版本记录。"""

    current: str | None
    expected: str

    def require_current(self) -> None:
        """严格校验版本，供只读启动检查和迁移后复查使用。"""
        if self.current is None:
            raise DatabaseSchemaError(DatabaseCode.MISSING_REVISION)

        if self.current != self.expected:
            raise DatabaseSchemaError(
                DatabaseCode.REVISION_MISMATCH,
                detail=(f"数据库迁移版本与应用不匹配，应用要求的版本为 {self.expected}"),
            )


def _load_history() -> MigrationHistory:
    try:
        directory = ScriptDirectory(
            Path(__file__).resolve().with_name("migrations"),
        )

        heads = directory.get_heads()

        if not heads:
            raise DatabaseSetupError(
                DatabaseCode.MISSING_SCRIPTS,
            )

        if len(heads) != 1:
            raise DatabaseSetupError(
                DatabaseCode.MULTIPLE_HEADS,
            )

        head = heads[0]

        revisions: set[str] = set()

        # 项目只允许单条线性历史。合并分支也可能只有一个 head。
        for script in directory.walk_revisions(head=head):
            if script.dependencies is not None or isinstance(script.down_revision, tuple):
                raise DatabaseSetupError(
                    DatabaseCode.NONLINEAR_HISTORY,
                )

            revisions.add(script.revision)

        revisions.remove(head)

        return MigrationHistory(
            head=head,
            ancestors=frozenset(revisions),
        )

    except MemoryError, DatabaseSetupError:
        raise

    except Exception as exc:
        # Alembic 会导入并执行版本模块，保留底层错误供诊断。
        raise DatabaseSetupError(
            DatabaseCode.SCRIPT_LOAD_FAILED,
        ) from exc


async def load_migration_history() -> MigrationHistory:
    """在工作线程中读取迁移脚本，调用方应在开启数据库事务前加载。"""
    return await asyncio.to_thread(_load_history)


def read_schema_version(
    connection: Connection,
    history: MigrationHistory,
) -> SchemaVersion:
    """读取当前连接可见的版本，拒绝多个版本及当前应用无法识别的版本。"""
    heads = MigrationContext.configure(connection).get_current_heads()

    if not heads:
        return SchemaVersion(
            current=None,
            expected=history.head,
        )

    if len(heads) != 1:
        raise DatabaseSchemaError(DatabaseCode.MULTIPLE_REVISIONS)

    current = heads[0]

    if current != history.head and current not in history.ancestors:
        raise DatabaseSchemaError(DatabaseCode.UNKNOWN_REVISION)

    return SchemaVersion(
        current=current,
        expected=history.head,
    )


def is_empty_sqlite_database(connection: Connection) -> bool:
    """仅当 SQLite 主库没有用户定义的结构对象时返回 True。"""
    if connection.dialect.name != "sqlite":
        return False

    # 这里描述物理空库，启动时对空版本表的例外另行判断。
    result = connection.exec_driver_sql("SELECT 1 FROM main.sqlite_schema WHERE name NOT GLOB 'sqlite_*' LIMIT 1")
    return result.first() is None


def is_empty_postgresql_schema(connection: Connection) -> bool:
    """检查当前 PostgreSQL schema，缺少目标或已存在依赖对象时拒绝初始化。"""
    if connection.dialect.name != "postgresql":
        return False

    result = connection.exec_driver_sql(
        """
        SELECT EXISTS (
            SELECT 1 FROM pg_catalog.pg_namespace AS n
            WHERE n.nspname = pg_catalog.current_schema()
              AND NOT EXISTS (
                  SELECT 1 FROM pg_catalog.pg_depend AS d
                  WHERE d.refclassid = 'pg_catalog.pg_namespace'::regclass
                    AND d.refobjid = n.oid
              )
        )
        """
    )
    return result.scalar_one() is True


def has_only_empty_version_table(connection: Connection) -> bool:
    """在迁移锁内确认目标仅有本项目 Alembic 使用的空版本表。"""
    if connection.dialect.name == "sqlite":
        objects = connection.exec_driver_sql(
            "SELECT type, name FROM main.sqlite_schema WHERE name NOT GLOB 'sqlite_*' LIMIT 2"
        )
        if objects.all() != [("table", "alembic_version")]:
            return False

        schema = "main"
        query = "SELECT 1 FROM main.alembic_version LIMIT 1"

    elif connection.dialect.name == "postgresql":
        # 保留所有 schema 依赖，避免遗漏视图、序列、自定义类型等对象。
        objects = connection.exec_driver_sql(
            """
            SELECT c.relname
            FROM pg_catalog.pg_depend AS d
            LEFT JOIN pg_catalog.pg_class AS c
              ON d.classid = 'pg_catalog.pg_class'::regclass
             AND c.oid = d.objid
             AND c.relnamespace = d.refobjid
             AND c.relkind = 'r'
             AND NOT c.relispartition
             AND NOT c.relrowsecurity
             AND NOT c.relhastriggers
             AND NOT c.relhasrules
            WHERE d.refclassid = 'pg_catalog.pg_namespace'::regclass
              AND d.refobjid = pg_catalog.current_schema()::regnamespace
            LIMIT 2
            """
        )
        if objects.scalars().all() != ["alembic_version"]:
            return False

        schema = connection.exec_driver_sql("SELECT pg_catalog.current_schema()").scalar_one()
        query = "SELECT 1 FROM alembic_version LIMIT 1"

    else:
        return False

    inspector = inspect(connection)
    columns = inspector.get_columns("alembic_version", schema=schema)

    if len(columns) != 1:
        return False

    column = columns[0]
    dtype = column["type"]

    return (
        column["name"] == "version_num"
        and isinstance(dtype, VARCHAR)
        and dtype.length == 32
        and not column["nullable"]
        and inspector.get_pk_constraint("alembic_version", schema=schema)["constrained_columns"] == ["version_num"]
        and connection.exec_driver_sql(query).first() is None
    )


def require_application_columns(
    connection: Connection,
    metadata: MetaData,
) -> None:
    """核对应用需要的表和列，允许附加列，不自动修复结构。"""
    names = [table.name for table in metadata.tables.values()]

    actual = inspect(connection).get_multi_columns(
        filter_names=names,
    )

    for table in metadata.tables.values():
        columns = actual.get((None, table.name), ())

        available = {column["name"] for column in columns}

        required = set(table.columns.keys())

        if not required.issubset(available):
            raise DatabaseSchemaError(
                DatabaseCode.INCOMPLETE_SCHEMA,
            )


async def check_schema_version(database: Database) -> None:
    """独立执行一次严格的版本预检，不建表、不迁移。"""
    history = await load_migration_history()

    async with database.transaction() as session:
        connection = await session.connection()
        version = await connection.run_sync(read_schema_version, history)
        version.require_current()
