"""在临时迁移目录中验证 Alembic 的配置选择、SQL 生成与连接归属。"""

import sqlite3
from argparse import Namespace
from contextlib import closing
from io import StringIO
from pathlib import Path
from shutil import copyfile

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import Script, ScriptDirectory
from sqlalchemy import inspect
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config.database import DatabaseSettings
from app.runtime import paths
from app.storage import migrations
from app.storage.engine import create_database_engine
from app.storage.model_registry import load_model_metadata

_REVISION = """
from alembic import op
import sqlalchemy as sa

revision = "probe001"
down_revision = None

def upgrade():
    op.create_table("config_probe", sa.Column("id", sa.Integer(), primary_key=True))

def downgrade():
    op.drop_table("config_probe")
"""


@pytest.fixture
def migration_scripts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # 使用项目的迁移环境和模板，版本文件与配置均限制在临时目录。
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path / "state")
    scripts = tmp_path / "migrations"
    (scripts / "versions").mkdir(parents=True)
    for filename in ("env.py", "script.py.mako"):
        copyfile(Path(migrations.__file__).with_name(filename), scripts / filename)
    return scripts


def _config(scripts: Path) -> Config:
    config = Config()
    config.set_main_option("script_location", str(scripts).replace("%", "%%"))
    return config


@pytest.fixture
def migration_config(migration_scripts: Path) -> Config:
    (migration_scripts / "versions" / "probe.py").write_text(_REVISION, encoding="utf-8")
    return _config(migration_scripts)


@pytest.fixture
def initial_config(migration_scripts: Path) -> Config:
    config = _config(migration_scripts)
    revision = command.revision(config, message="create initial schema", autogenerate=True)
    assert isinstance(revision, Script)
    assert revision.down_revision is None
    assert ScriptDirectory.from_config(config).get_heads() == [revision.revision]
    source = Path(revision.path).read_text(encoding="utf-8")
    assert "UTCDateTime" not in source
    assert "app.storage" not in source
    assert "sa.DateTime(timezone=True)" in source
    return config


def _select_postgresql(path: Path) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        '[database]\ndriver = "postgresql"\n[database.postgresql]\nusername = "demo"\ndatabase = "example"\n',
        encoding="utf-8",
    )


@pytest.mark.parametrize("driver", ["sqlite", "postgresql"])
def test_offline_uses_selected_dialect(migration_config: Config, driver: str) -> None:
    path = paths.default_config_file()
    if driver == "postgresql":
        _select_postgresql(path)
    output = StringIO()
    migration_config.output_buffer = output
    command.upgrade(migration_config, "head", sql=True)

    sql = output.getvalue()
    assert "CREATE TABLE config_probe" in sql
    assert ("id SERIAL" if driver == "postgresql" else "id INTEGER") in sql
    if driver == "sqlite":
        assert not path.parent.exists()
    else:
        assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("filename", [None, "nested/agent.sqlite3"], ids=["defaults", "configured"])
def test_online_uses_current_sqlite_path(migration_config: Config, filename: str | None) -> None:
    path = paths.default_config_file()
    if filename is not None:
        path.parent.mkdir()
        path.write_text(f'[database.sqlite]\npath = "{filename}"\n', encoding="utf-8")
    target = path.parent / (filename or "my-agent.sqlite3")

    command.upgrade(migration_config, "head")

    assert path.exists() is (filename is not None)
    assert target.is_file()
    with closing(sqlite3.connect(target)) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("probe001",)
        assert connection.execute("SELECT count(*) FROM config_probe").fetchone() == (0,)

    command.downgrade(migration_config, "base")
    with closing(sqlite3.connect(target)) as connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE name='config_probe'").fetchone() is None


@pytest.mark.asyncio
async def test_injected_connection_skips_config_and_preserves_transaction(
    migration_config: Config, tmp_path: Path
) -> None:
    path = paths.default_config_file()
    path.parent.mkdir()
    path.write_text("[invalid", encoding="utf-8")

    def upgrade(connection: Connection) -> None:
        migration_config.attributes["connection"] = connection
        command.upgrade(migration_config, "head")

    engine = create_database_engine(DatabaseSettings(data_dir=tmp_path))
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            await connection.run_sync(upgrade)
            assert (await connection.exec_driver_sql("SELECT count(*) FROM config_probe")).scalar_one() == 0
            await transaction.rollback()
            result = await connection.exec_driver_sql("SELECT name FROM sqlite_master WHERE name='config_probe'")
            assert result.first() is None
    finally:
        await engine.dispose()


def test_rejects_extra_arguments_and_invalid_connections(migration_config: Config) -> None:
    migration_config.cmd_opts = Namespace(x=["driver=postgresql"])
    with pytest.raises(ValueError, match="-x"):
        command.upgrade(migration_config, "head")

    migration_config.cmd_opts = None
    migration_config.attributes["connection"] = object()
    with pytest.raises(TypeError, match="run_sync"):
        command.upgrade(migration_config, "head")
    assert not paths.data_dir().exists()


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_failed_upgrade_rolls_back_and_disposes_engine(
    migration_scripts: Path, migration_config: Config, monkeypatch: pytest.MonkeyPatch, cleanup_fails: bool
) -> None:
    # 建表后在同一版本中失败，验证事务回滚及清理异常不会掩盖原始错误。
    script = _REVISION.replace("def downgrade():", '    raise RuntimeError("probe failed")\n\ndef downgrade():')
    (migration_scripts / "versions" / "probe.py").write_text(script, encoding="utf-8")
    original = AsyncEngine.dispose
    disposed = []

    async def dispose(engine: AsyncEngine) -> None:
        await original(engine)
        disposed.append(engine)
        if cleanup_fails:
            raise OSError("cleanup failed")

    monkeypatch.setattr(AsyncEngine, "dispose", dispose)
    with pytest.raises(RuntimeError, match="probe failed") as failure:
        command.upgrade(migration_config, "head")
    assert len(disposed) == 1
    if cleanup_fails:
        assert any("OSError" in note for note in failure.value.__notes__)
    target = paths.data_dir() / "my-agent.sqlite3"
    assert target.is_file()
    with closing(sqlite3.connect(target)) as connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE name='config_probe'").fetchone() is None


def test_one_revision_renders_sql_for_both_backends(initial_config: Config) -> None:
    for dialect in ("sqlite", "postgresql"):
        if dialect == "postgresql":
            _select_postgresql(paths.default_config_file())
        output = StringIO()
        initial_config.output_buffer = output
        command.upgrade(initial_config, "head", sql=True)
        sql = output.getvalue()
        assert (
            sql.index("CREATE TABLE credentials")
            < sql.index("CREATE TABLE model_providers")
            < sql.index("CREATE TABLE models")
        )
        assert "uq_models_provider_id_remote_model_id" in sql
        assert "ck_credentials_source_fields" in sql
        assert sql.count("ON DELETE RESTRICT") == 2
        if dialect == "postgresql":
            assert "id UUID" in sql
            assert "TIMESTAMP WITH TIME ZONE" in sql
            assert "sealed_secret BYTEA" in sql
        else:
            assert "id CHAR(32)" in sql
            assert "created_at DATETIME" in sql
            assert "sealed_secret BLOB" in sql
            assert "ck_models_enabled_boolean" in sql


def test_generated_revision_matches_sqlite_models_after_reupgrade(initial_config: Config) -> None:
    command.upgrade(initial_config, "head")
    command.current(initial_config, check_heads=True)
    command.check(initial_config)
    command.downgrade(initial_config, "base")
    with closing(sqlite3.connect(paths.data_dir() / "my-agent.sqlite3")) as connection:
        tables = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        assert tables == [("alembic_version",)]
        assert connection.execute("SELECT version_num FROM alembic_version").fetchall() == []
    command.upgrade(initial_config, "head")
    command.check(initial_config)


def _round_trip(connection: Connection, config: Config) -> None:
    config.attributes["connection"] = connection
    if connection.dialect.name == "postgresql":
        # 仅允许当前连接的临时命名空间，禁止在已有业务 schema 中建表或删表。
        connection.exec_driver_sql("SET LOCAL search_path = pg_temp, pg_catalog")
        connection.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
        connection.exec_driver_sql("CREATE TEMPORARY TABLE migration_guard (id INTEGER) ON COMMIT DROP")
        assert connection.exec_driver_sql(
            "SELECT current_schema() = pg_my_temp_schema()::regnamespace::text"
        ).scalar_one()

    metadata = load_model_metadata()
    command.upgrade(config, "head")
    schema = inspect(connection)
    if connection.dialect.name == "postgresql":
        assert set(schema.get_temp_table_names()) == {*metadata.tables, "alembic_version", "migration_guard"}
    else:
        assert set(schema.get_table_names()) == {*metadata.tables, "alembic_version"}
    for table in metadata.sorted_tables:
        assert [col["name"] for col in schema.get_columns(table.name)] == list(table.columns.keys())
    command.current(config, check_heads=True)
    command.downgrade(config, "base")
    assert not any(inspect(connection).has_table(name) for name in metadata.tables)
    command.upgrade(config, "head")
    command.current(config, check_heads=True)


@pytest.mark.asyncio
async def test_generated_revision_in_caller_transaction(
    initial_config: Config, _postgresql_settings: DatabaseSettings | None, tmp_path: Path
) -> None:
    settings = _postgresql_settings or DatabaseSettings(data_dir=tmp_path / "separate")
    engine = create_database_engine(settings)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                await connection.run_sync(_round_trip, initial_config)
                assert transaction.is_active
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()
