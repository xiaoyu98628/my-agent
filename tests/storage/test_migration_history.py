"""运行项目保存的迁移，验证初始版本的数据约束、回退行为和最新版本与 ORM 的一致性。"""

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from alembic.script import Script, ScriptDirectory
from sqlalchemy import CheckConstraint, UniqueConstraint, inspect
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.bootstrap.model_registry import load_model_metadata
from app.runtime import paths
from app.storage.orm.checks import DDL_DIALECT_KEY
from tests.storage.schema_checks import check_foreign_keys

# 固定初始迁移的顺序。将来 ORM 新增表时，这段历史仍应能够独立回放。
_VERSIONED_TABLES = (
    "credentials",
    "workspace_groups",
    "model_providers",
    "workspaces",
    "conversations",
    "models",
    "conversation_threads",
    "conversation_runs",
)
_INITIAL_TABLES = (
    *_VERSIONED_TABLES,
    "conversation_entries",
    "conversation_run_attempts",
    "conversation_run_steps",
    "conversation_context_compactions",
    "file_store_metadata",
    "file_objects",
    "files",
)


def _history(directory: ScriptDirectory) -> list[Script]:
    versions = list(directory.walk_revisions())
    versions.reverse()
    return versions


def test_project_history_is_linear_and_starts_with_initial_revisions(project_config: Config) -> None:
    directory = ScriptDirectory.from_config(project_config)
    versions = _history(directory)
    assert len(versions) >= len(_INITIAL_TABLES)
    assert directory.get_bases() == [versions[0].revision]
    assert directory.get_heads() == [versions[-1].revision]
    assert all(script.dependencies is None for script in versions)
    for parent, child in zip(versions[:-1], versions[1:], strict=True):
        assert child.down_revision == parent.revision


def test_sqlite_project_head_matches_orm_after_replay(project_config: Config) -> None:
    command.upgrade(project_config, "head")
    command.current(project_config, check_heads=True)
    command.check(project_config)
    command.downgrade(project_config, "base")
    command.upgrade(project_config, "head")
    command.check(project_config)
    assert not paths.default_config_file().exists()


def _verify_schema(connection: Connection) -> None:
    inspector = inspect(connection)
    metadata = load_model_metadata()
    for table in metadata.sorted_tables:
        columns = inspector.get_columns(table.name)
        assert [c["name"] for c in columns] == list(table.columns.keys())
        assert {c["name"] for c in columns if c["nullable"]} == {c.name for c in table.columns if c.nullable}
        expected_key = "slot" if table.name == "file_store_metadata" else "id"
        assert inspector.get_pk_constraint(table.name)["constrained_columns"] == [expected_key]
        expected_unique = {tuple(c.columns.keys()) for c in table.constraints if isinstance(c, UniqueConstraint)}
        assert {tuple(c["column_names"]) for c in inspector.get_unique_constraints(table.name)} == expected_unique
        dialect = connection.dialect.name
        expected_checks = {
            c.name
            for c in table.constraints
            if isinstance(c, CheckConstraint) and c.info.get(DDL_DIALECT_KEY, dialect) == dialect
        }
        # 即使以后出现列级约束，也要独立核对，不能只依赖 Alembic 的差异检查。
        expected_checks.update(
            constraint.name
            for column in table.columns
            for constraint in column.constraints
            if isinstance(constraint, CheckConstraint)
        )
        if connection.dialect.supports_native_boolean:
            expected_checks.discard(f"ck_{table.name}_enabled_boolean")
        assert {c["name"] for c in inspector.get_check_constraints(table.name)} == expected_checks
        if connection.dialect.supports_comments:
            assert inspector.get_table_comment(table.name)["text"] == table.comment
            for column in columns:
                assert column.get("comment") == table.c[column["name"]].comment

    check_foreign_keys(inspector, metadata)


def _assert_step(connection: Connection, count: int, revision: str | None) -> None:
    expected = set(_INITIAL_TABLES[:count])
    inspector = inspect(connection)
    if connection.dialect.name == "postgresql":
        assert set(inspector.get_temp_table_names()) == expected | {"alembic_version", "migration_guard"}
    else:
        assert set(inspector.get_table_names()) == expected | {"alembic_version"}
    current = connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one_or_none()
    assert current == revision


def _run_history(connection: Connection, config: Config) -> None:
    config.attributes["connection"] = connection
    initial = _history(ScriptDirectory.from_config(config))[: len(_INITIAL_TABLES)]
    assert len(initial) == len(_INITIAL_TABLES)
    for count, script in enumerate(initial, start=1):
        command.upgrade(config, script.revision)
        _assert_step(connection, count, script.revision)
    for count in reversed(range(len(initial))):
        command.downgrade(config, "-1")
        _assert_step(connection, count, initial[count - 1].revision if count else None)
    command.upgrade(config, "head")
    command.current(config, check_heads=True)
    _verify_schema(connection)


@pytest.mark.asyncio
async def test_project_revisions_upgrade_and_downgrade_one_table_at_a_time(
    project_config: Config, migration_connection: AsyncConnection
) -> None:
    await migration_connection.run_sync(_run_history, project_config)


def _populate_initial_tables(connection: Connection, config: Config) -> None:
    # 使用初始版本的列名直接写入，避免未来 ORM 的默认值或校验掩盖历史迁移问题。
    config.attributes["connection"] = connection
    command.upgrade(config, "+1")
    connection.exec_driver_sql(
        """INSERT INTO credentials (id, kind, source, env_name, created_at, updated_at)
           VALUES ('00000000000000000000000000000001', 'api_key', 'env', 'DEMO_TOKEN',
                   CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"""
    )
    command.upgrade(config, "+1")
    connection.exec_driver_sql(
        """INSERT INTO workspace_groups (id, name, created_at, updated_at)
           VALUES ('00000000000000000000000000000004', '测试分组', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"""
    )
    command.upgrade(config, "+1")
    connection.exec_driver_sql(
        """INSERT INTO model_providers
               (id, name, protocol, base_url, auth_type, credential_id, enabled, created_at, updated_at)
           SELECT '00000000000000000000000000000002', '测试连接', 'chat_completions',
                  'https://gateway.example.test/v1', 'api_key', id, TRUE, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
           FROM credentials"""
    )
    command.upgrade(config, "+1")
    connection.exec_driver_sql(
        """INSERT INTO workspaces (id, group_id, name, additional_paths, created_at, updated_at)
           SELECT '00000000000000000000000000000005', id, '测试工作区', '[]',
                  CURRENT_TIMESTAMP, CURRENT_TIMESTAMP FROM workspace_groups"""
    )
    command.upgrade(config, "+1")
    connection.exec_driver_sql(
        """INSERT INTO conversations (id, workspace_id, title, created_at, updated_at)
           SELECT '00000000000000000000000000000006', id, '测试会话',
                  CURRENT_TIMESTAMP, CURRENT_TIMESTAMP FROM workspaces"""
    )
    command.upgrade(config, "+1")
    connection.exec_driver_sql(
        """INSERT INTO models (id, provider_id, remote_model_id, display_name, enabled, created_at, updated_at)
           SELECT '00000000000000000000000000000003', id, 'demo-chat', '测试模型', TRUE,
                  CURRENT_TIMESTAMP, CURRENT_TIMESTAMP FROM model_providers"""
    )
    assert connection.exec_driver_sql(
        """SELECT c.env_name, p.name, m.remote_model_id FROM models m
           JOIN model_providers p ON m.provider_id = p.id
           JOIN credentials c ON p.credential_id = c.id"""
    ).one() == ("DEMO_TOKEN", "测试连接", "demo-chat")
    command.upgrade(config, "+1")
    connection.exec_driver_sql(
        """INSERT INTO conversation_threads
               (id, conversation_id, kind, inheritance_mode, model_snapshot, agent_snapshot,
                last_sequence, created_at, updated_at)
           SELECT '0000000000000000000000000000000b', id, 'main', 'none', '{"version":1}', '{"version":1}',
                  1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP FROM conversations"""
    )
    command.upgrade(config, "+1")
    connection.exec_driver_sql(
        """INSERT INTO conversation_runs
               (id, conversation_id, thread_id, kind, request_id, input_data, model_snapshot, agent_snapshot,
                created_at, updated_at)
           SELECT '00000000000000000000000000000008', conversation_id, id, 'chat',
                  '00000000000000000000000000000010', '{"version":1,"entry_sequence":1}',
                  model_snapshot, agent_snapshot, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP FROM conversation_threads"""
    )
    command.upgrade(config, "+1")
    connection.exec_driver_sql(
        """INSERT INTO conversation_entries (id, thread_id, run_id, sequence, kind, data, created_at, updated_at)
           SELECT '00000000000000000000000000000007', thread_id, id, 1,
                  'user_message', '{"version":1,"blocks":[{"type":"text","text":"你好"}]}',
                  CURRENT_TIMESTAMP, CURRENT_TIMESTAMP FROM conversation_runs"""
    )


@pytest_asyncio.fixture
async def populated_connection(project_config: Config, migration_connection: AsyncConnection) -> AsyncConnection:
    await migration_connection.run_sync(_populate_initial_tables, project_config)
    return migration_connection


@pytest.mark.asyncio
async def test_file_store_revision_seeds_one_row_and_preserves_existing_messages(
    project_config: Config, populated_connection: AsyncConnection
) -> None:
    connection = populated_connection
    scripts = _history(ScriptDirectory.from_config(project_config))
    (script,) = [step for step in scripts if step.doc == "create file_store_metadata"]
    previous = script.down_revision
    assert isinstance(previous, str)
    query = "SELECT slot, state, store_id, format_version, revision, created_at, updated_at FROM file_store_metadata"
    message = "SELECT id, data FROM conversation_entries"
    original = (await connection.exec_driver_sql(message)).one()

    def upgrade(sync: Connection) -> None:
        project_config.attributes["connection"] = sync
        command.upgrade(project_config, previous)
        assert not inspect(sync).has_table("file_store_metadata")
        command.upgrade(project_config, script.revision)
        row = sync.exec_driver_sql(query).one()
        assert tuple(row[:5]) == (1, "unbound", None, None, 1)
        assert row.created_at is not None and row.created_at == row.updated_at
        assert sync.exec_driver_sql(message).one() == original

    def downgrade(sync: Connection) -> None:
        project_config.attributes["connection"] = sync
        command.downgrade(project_config, previous)
        assert not inspect(sync).has_table("file_store_metadata")
        assert sync.exec_driver_sql(message).one() == original

    await connection.run_sync(upgrade)
    await _check_revision(connection, "file_store_metadata")
    await connection.run_sync(downgrade)
    await connection.run_sync(upgrade)


async def _insert_ready_object(connection: AsyncConnection) -> None:
    # 绕过 ORM 的参数转换，直接验证迁移创建的数据库约束。
    digest = "00" * 32
    binary = f"X'{digest}'" if connection.dialect.name == "sqlite" else f"decode('{digest}', 'hex')"
    await connection.exec_driver_sql(
        f"""INSERT INTO file_objects (id, storage_key, status, sha256, size_bytes, created_at, updated_at)
            VALUES ('00000000000000000000000000000001', 'one', 'ready', {binary}, 0,
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"""
    )


@pytest.mark.asyncio
async def test_file_objects_digest_and_ready_uniqueness(
    project_config: Config, migration_connection: AsyncConnection
) -> None:
    def upgrade(sync: Connection) -> None:
        project_config.attributes["connection"] = sync
        command.upgrade(project_config, "head")

    connection = migration_connection
    await connection.run_sync(upgrade)
    await _insert_ready_object(connection)
    await _check_revision(connection, "file_objects")
    if connection.dialect.name == "sqlite":
        with pytest.raises(IntegrityError, match="ck_file_objects_sha256_blob_valid"):
            async with connection.begin_nested():
                await connection.exec_driver_sql("UPDATE file_objects SET sha256 = '12345678901234567890123456789012'")
        # 用合法的待删除状态单独检查计数，避免被非删除状态必须为零的约束提前拦截。
        for column in ("size_bytes", "delete_attempts"):
            for invalid_number in ("1.5", "'invalid'"):
                with pytest.raises(IntegrityError, match=f"ck_file_objects_{column}_valid"):
                    async with connection.begin_nested():
                        await connection.exec_driver_sql(
                            "UPDATE file_objects SET status = 'deleting', gc_after = CURRENT_TIMESTAMP, "
                            f"{column} = {invalid_number}"
                        )

    for size in (31, 33):
        value = "00" * size
        invalid = f"X'{value}'" if connection.dialect.name == "sqlite" else f"decode('{value}', 'hex')"
        with pytest.raises(IntegrityError, match="ck_file_objects_sha256_length_valid"):
            async with connection.begin_nested():
                await connection.exec_driver_sql(f"UPDATE file_objects SET sha256 = {invalid}")

    await connection.exec_driver_sql(
        """INSERT INTO file_objects
               (id, storage_key, status, sha256, size_bytes, last_error_code, created_at, updated_at)
           SELECT '00000000000000000000000000000002', 'two', 'unavailable', sha256, size_bytes,
                  'object_missing', created_at, updated_at FROM file_objects WHERE storage_key = 'one'"""
    )
    with pytest.raises(IntegrityError, match=r"uq_file_objects_ready_sha256|file_objects\.sha256"):
        async with connection.begin_nested():
            await connection.exec_driver_sql(
                "UPDATE file_objects SET status = 'ready', last_error_code = NULL WHERE storage_key = 'two'"
            )


@pytest.mark.asyncio
async def test_files_revision_preserves_shared_object_on_downgrade(
    project_config: Config, migration_connection: AsyncConnection
) -> None:
    connection = migration_connection
    scripts = _history(ScriptDirectory.from_config(project_config))
    (script,) = [step for step in scripts if step.doc == "create files"]
    previous = script.down_revision
    assert isinstance(previous, str)

    def upgrade(sync: Connection, revision: str) -> None:
        project_config.attributes["connection"] = sync
        command.upgrade(project_config, revision)

    def downgrade(sync: Connection) -> None:
        project_config.attributes["connection"] = sync
        command.downgrade(project_config, previous)
        assert not inspect(sync).has_table("files")

    await connection.run_sync(upgrade, previous)
    await _insert_ready_object(connection)
    query = "SELECT * FROM file_objects"
    original = (await connection.exec_driver_sql(query)).one()
    await connection.run_sync(upgrade, script.revision)
    assert (await connection.exec_driver_sql("SELECT COUNT(*) FROM files")).scalar_one() == 0
    for key, name in ((2, "logo.png"), (3, "brand.png")):
        await connection.exec_driver_sql(
            f"""INSERT INTO files (id, object_id, name, media_type, created_at)
                SELECT '{key:032x}', id, '{name}', 'image/png', CURRENT_TIMESTAMP FROM file_objects"""
        )
    rows = await connection.exec_driver_sql("SELECT name, object_id FROM files ORDER BY name")
    assert rows.all() == [("brand.png", original.id), ("logo.png", original.id)]
    for statement, constraint in (
        ("UPDATE files SET name = '..'", "ck_files_name_valid"),
        ("UPDATE files SET media_type = 'image/png/extra'", "ck_files_media_type_valid"),
        ("DELETE FROM file_objects", "fk_files_object_id_file_objects_id|FOREIGN KEY constraint failed"),
    ):
        with pytest.raises(IntegrityError, match=constraint):
            async with connection.begin_nested():
                await connection.exec_driver_sql(statement)

    await connection.run_sync(downgrade)
    assert (await connection.exec_driver_sql(query)).one() == original
    await connection.run_sync(upgrade, script.revision)
    assert (await connection.exec_driver_sql("SELECT COUNT(*) FROM files")).scalar_one() == 0
    assert (await connection.exec_driver_sql(query)).one() == original


@pytest.mark.asyncio
async def test_head_accepts_compaction_after_existing_message(
    project_config: Config, populated_connection: AsyncConnection
) -> None:
    def replay(connection: Connection) -> None:
        project_config.attributes["connection"] = connection
        command.upgrade(project_config, "head")
        # 约束名不变时，仍需验证迁移后的数据库确实允许新增的条目类型。
        connection.exec_driver_sql("UPDATE conversation_threads SET last_sequence = 2")
        connection.exec_driver_sql(
            """INSERT INTO conversation_entries (id, thread_id, sequence, kind, data, created_at, updated_at)
               SELECT '0000000000000000000000000000000d', id, 2, 'context_compacted',
                      '{"version":1,"trigger":"manual","through_sequence":1,"token_usage":null}',
                      CURRENT_TIMESTAMP, CURRENT_TIMESTAMP FROM conversation_threads"""
        )
        rows = connection.exec_driver_sql("SELECT sequence, kind FROM conversation_entries ORDER BY sequence")
        assert rows.all() == [(1, "user_message"), (2, "context_compacted")]

    await populated_connection.run_sync(replay)


@pytest.mark.asyncio
async def test_head_stores_automatic_compaction_without_new_history_entry(
    project_config: Config, populated_connection: AsyncConnection
) -> None:
    def replay(connection: Connection) -> None:
        project_config.attributes["connection"] = connection
        command.upgrade(project_config, "head")
        _insert_compaction_step(connection)
        connection.exec_driver_sql(
            """INSERT INTO conversation_context_compactions
                   (id, thread_id, step_id, trigger, scope, through_sequence, summary, created_at)
               SELECT '0000000000000000000000000000000e', thread_id, '0000000000000000000000000000000f',
                      'automatic', 'thread', sequence, '用户打了招呼。', CURRENT_TIMESTAMP
               FROM conversation_entries WHERE kind = 'user_message'"""
        )
        row = connection.exec_driver_sql(
            """SELECT c.summary, c.entry_sequence, c.token_usage, e.kind, e.superseded_at
               FROM conversation_context_compactions c JOIN conversation_entries e
               ON e.thread_id = c.thread_id AND e.sequence = c.through_sequence"""
        )
        assert row.one() == ("用户打了招呼。", None, None, "user_message", None)
        assert connection.exec_driver_sql("SELECT count(*) FROM conversation_entries").scalar_one() == 1

    await populated_connection.run_sync(replay)


def _insert_compaction_step(connection: Connection) -> None:
    connection.exec_driver_sql(
        """UPDATE conversation_runs SET last_step_no = 1, status = 'waiting', wait_reason = 'user_input',
                  started_at = CURRENT_TIMESTAMP"""
    )
    connection.exec_driver_sql(
        """INSERT INTO conversation_run_attempts
               (id, run_id, attempt_no, start_reason, status, started_at, created_at, updated_at)
           SELECT '00000000000000000000000000000011', id, 1, 'initial', 'waiting',
                  started_at, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP FROM conversation_runs"""
    )
    connection.exec_driver_sql(
        """INSERT INTO conversation_run_steps
               (id, run_id, attempt_id, step_no, operation_id, kind, name, status,
                input_data, result_data, started_at, finished_at, created_at, updated_at)
           SELECT '0000000000000000000000000000000f', run_id, id, 1, '0000000000000000000000000000000f',
                  'context_compaction', 'summarize_context', 'completed',
                  '{"version":1,"scope":"thread","trigger":"automatic","through_sequence":1}',
                  '{"version":1,"outcome":"compacted","compaction_id":"00000000-0000-0000-0000-00000000000e"}',
                  started_at, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
           FROM conversation_run_attempts"""
    )


@pytest.mark.asyncio
async def test_step_revision_enforces_numbers_and_preserves_attempt_on_downgrade(
    project_config: Config, populated_connection: AsyncConnection
) -> None:
    def upgrade(connection: Connection) -> None:
        project_config.attributes["connection"] = connection
        command.upgrade(project_config, "+2")
        assert not inspect(connection).has_table("conversation_context_compactions")
        assert connection.exec_driver_sql("SELECT last_step_no FROM conversation_runs").scalar_one() == 0
        _insert_compaction_step(connection)

    def downgrade(connection: Connection) -> None:
        project_config.attributes["connection"] = connection
        command.downgrade(project_config, "-1")
        assert not inspect(connection).has_table("conversation_run_steps")
        assert connection.exec_driver_sql("SELECT attempt_no FROM conversation_run_attempts").scalar_one() == 1

    connection = populated_connection
    await connection.run_sync(upgrade)
    await _check_revision(connection, "conversation_run_steps")
    for table, column in (("conversation_runs", "last_step_no"), ("conversation_run_steps", "step_no")):
        values = ["-1"]
        if column == "step_no":
            values.append("0")
        if connection.dialect.name == "sqlite":
            values.extend(("1.5", "'invalid'"))
        for value in values:
            with pytest.raises(IntegrityError, match=f"ck_{table}_{column}_valid"):
                async with connection.begin_nested():
                    await connection.exec_driver_sql(f"UPDATE {table} SET {column} = {value}")
        assert (await connection.exec_driver_sql(f"SELECT {column} FROM {table}")).scalar_one() == 1
    await connection.run_sync(downgrade)


@pytest.mark.asyncio
async def test_model_revision_preserves_existing_workspace(
    project_config: Config, populated_connection: AsyncConnection
) -> None:
    def replay(connection: Connection) -> None:
        project_config.attributes["connection"] = connection
        # 回退条目、执行、线程和模型，检查较早创建的会话与工作区不受影响。
        command.downgrade(project_config, "-4")
        assert not inspect(connection).has_table("models")
        assert not inspect(connection).has_table("conversation_threads")
        assert not inspect(connection).has_table("conversation_runs")
        assert not inspect(connection).has_table("conversation_entries")
        command.upgrade(project_config, "+4")
        assert inspect(connection).has_table("models")
        assert inspect(connection).has_table("conversation_threads")
        assert inspect(connection).has_table("conversation_runs")
        assert inspect(connection).has_table("conversation_entries")
        assert connection.exec_driver_sql(
            """SELECT w.name, g.name, c.title FROM workspaces w
               JOIN conversations c ON c.workspace_id = w.id
               JOIN workspace_groups g ON w.group_id = g.id"""
        ).one() == ("测试工作区", "测试分组", "测试会话")

    await populated_connection.run_sync(replay)


@pytest.mark.asyncio
@pytest.mark.parametrize("table", _VERSIONED_TABLES)
async def test_initial_revision_is_a_positive_integer(populated_connection: AsyncConnection, table: str) -> None:
    await _check_revision(populated_connection, table)


async def _check_revision(connection: AsyncConnection, table: str) -> None:
    # 使用迁移创建的真实表和原生 SQL，避免 ORM 的校验或默认值掩盖数据库缺陷。
    query = f"SELECT revision FROM {table}"
    assert (await connection.exec_driver_sql(query)).scalar_one() == 1
    await connection.exec_driver_sql(f"UPDATE {table} SET revision = revision + 1")
    assert (await connection.exec_driver_sql(query)).scalar_one() == 2

    with pytest.raises(IntegrityError):
        async with connection.begin_nested():
            await connection.exec_driver_sql(f"UPDATE {table} SET revision = NULL")

    # SQLite 的类型亲和性还允许 BIGINT 列存储小数和文本。
    values = ("0", "-1", "1.5", "'invalid'") if connection.dialect.name == "sqlite" else ("0", "-1")
    for value in values:
        with pytest.raises(IntegrityError, match=f"ck_{table}_revision_valid"):
            async with connection.begin_nested():
                await connection.exec_driver_sql(f"UPDATE {table} SET revision = {value}")
    assert (await connection.exec_driver_sql(query)).scalar_one() == 2


@pytest.mark.asyncio
async def test_attempt_revision_preserves_existing_run_and_entry(
    project_config: Config, populated_connection: AsyncConnection
) -> None:
    connection = populated_connection
    table = "conversation_run_attempts"
    query = (
        "SELECT r.id, r.status, r.revision, e.id FROM conversation_runs r "
        "JOIN conversation_entries e ON e.run_id = r.id"
    )

    def upgrade(sync: Connection) -> None:
        project_config.attributes["connection"] = sync
        command.upgrade(project_config, "+1")
        assert not inspect(sync).has_table("conversation_run_steps")

    def downgrade(sync: Connection) -> None:
        project_config.attributes["connection"] = sync
        command.downgrade(project_config, "-1")
        count = _INITIAL_TABLES.index("conversation_run_attempts")
        entries = _history(ScriptDirectory.from_config(project_config))[count - 1]
        _assert_step(sync, count, entries.revision)

    await connection.exec_driver_sql(
        "UPDATE conversation_runs SET status = 'waiting', wait_reason = 'approval', started_at = CURRENT_TIMESTAMP"
    )
    original = (await connection.exec_driver_sql(query)).one()
    await connection.run_sync(upgrade)
    assert (await connection.exec_driver_sql(query)).one() == original
    assert (await connection.exec_driver_sql("SELECT COUNT(*) FROM conversation_run_attempts")).scalar_one() == 0

    await connection.exec_driver_sql(
        """INSERT INTO conversation_run_attempts
               (id, run_id, attempt_no, start_reason, status, started_at, created_at, updated_at)
           SELECT '00000000000000000000000000000011', id, 1, 'initial', 'waiting', started_at,
                  CURRENT_TIMESTAMP, CURRENT_TIMESTAMP FROM conversation_runs"""
    )
    await _check_revision(connection, table)
    # 保持启动原因与编号范围相符，单独验证 SQLite 不接受非整数编号。
    if connection.dialect.name == "sqlite":
        for value in ("1.5", "'invalid'"):
            with pytest.raises(IntegrityError, match="ck_conversation_run_attempts_attempt_no_valid"):
                async with connection.begin_nested():
                    await connection.exec_driver_sql(
                        f"UPDATE conversation_run_attempts SET attempt_no = {value}, start_reason = 'retry'"
                    )
    with pytest.raises(IntegrityError, match="ck_conversation_run_attempts_lease_valid"):
        async with connection.begin_nested():
            await connection.exec_driver_sql("UPDATE conversation_run_attempts SET status = 'running'")

    await connection.run_sync(downgrade)
    assert (await connection.exec_driver_sql(query)).one() == original
    await connection.run_sync(upgrade)
    assert (await connection.exec_driver_sql("SELECT COUNT(*) FROM conversation_run_attempts")).scalar_one() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        ("UPDATE credentials SET key_id = 'unexpected'", "ck_credentials_source_fields"),
        ("UPDATE credentials SET source = 'encrypted', env_name = NULL", "ck_credentials_source_fields"),
        ("UPDATE model_providers SET credential_id = NULL", "ck_model_providers_enabled_auth_has_credential"),
        ("UPDATE model_providers SET auth_type = 'none'", "ck_model_providers_anonymous_without_credential"),
        ("UPDATE model_providers SET auth_type = 'bearer'", "ck_model_providers_auth_type_valid"),
        ("UPDATE model_providers SET auth_type = 'x_api_key'", "ck_model_providers_auth_type_valid"),
        ("UPDATE models SET max_output_tokens = 0", "ck_models_max_output_tokens_valid"),
        ("UPDATE conversations SET title = '   '", "ck_conversations_title_not_blank"),
        ("UPDATE conversations SET title_source = 'auto'", "ck_conversations_title_source_valid"),
        ("UPDATE conversation_threads SET last_sequence = -1", "ck_conversation_threads_last_sequence_valid"),
        ("UPDATE conversation_threads SET parent_thread_id = id", "ck_conversation_threads_parent_valid"),
        ("UPDATE conversation_threads SET title = '重复标题'", "ck_conversation_threads_title_valid"),
        ("UPDATE conversation_runs SET kind = 'other'", "ck_conversation_runs_kind_valid"),
        ("UPDATE conversation_runs SET kind = 'agent_task'", "ck_conversation_runs_parent_valid"),
        ("UPDATE conversation_runs SET wait_reason = 'approval'", "ck_conversation_runs_wait_reason_valid"),
        ("UPDATE conversation_runs SET status = 'running'", "ck_conversation_runs_lifecycle_valid"),
        ("UPDATE conversation_runs SET result_data = '{}'", "ck_conversation_runs_result_valid"),
        ("UPDATE conversation_runs SET error_code = 'error'", "ck_conversation_runs_error_valid"),
        (
            "UPDATE conversation_threads SET forked_from_thread_id = id, "
            "inheritance_mode = 'prefix', inherited_through_sequence = 1",
            "ck_conversation_threads_fork_valid",
        ),
        (
            "UPDATE conversation_threads SET inheritance_mode = 'prefix', inherited_through_sequence = 2",
            "ck_conversation_threads_inheritance_valid",
        ),
        (
            "UPDATE conversations SET title_source = 'manual', branch_title_number = 2",
            "ck_conversations_branch_title_number_valid",
        ),
        (
            "UPDATE conversations SET title_source = 'generated', branch_title_number = 1",
            "ck_conversations_branch_title_number_valid",
        ),
        ("UPDATE conversation_entries SET sequence = 0", "ck_conversation_entries_sequence_valid"),
        ("UPDATE conversation_entries SET run_id = NULL", "ck_conversation_entries_kind_run_valid"),
        ("UPDATE conversation_entries SET kind = 'agent_task'", "ck_conversation_entries_sender_valid"),
        ("UPDATE conversation_entries SET delivery_id = id", "ck_conversation_entries_delivery_valid"),
        (
            "UPDATE conversation_entries SET kind = 'thread_message', run_id = NULL, sender_thread_id = id",
            "ck_conversation_entries_delivery_valid",
        ),
        (
            "UPDATE conversation_entries SET kind = 'agent_task', sender_thread_id = thread_id",
            "ck_conversation_entries_sender_valid",
        ),
        (
            "UPDATE conversation_entries SET source_entry_id = id, source_run_id = run_id, run_id = NULL",
            "ck_conversation_entries_source_entry_valid",
        ),
        (
            "UPDATE conversation_entries SET source_entry_id = thread_id, source_run_id = run_id",
            "ck_conversation_entries_kind_run_valid",
        ),
        (
            "UPDATE conversation_entries SET source_entry_id = thread_id, run_id = NULL",
            "ck_conversation_entries_kind_run_valid",
        ),
        ("UPDATE conversation_entries SET kind = 'model_changed'", "ck_conversation_entries_kind_run_valid"),
        ("UPDATE conversation_entries SET kind = 'unexpected'", "ck_conversation_entries_kind_run_valid"),
    ],
)
async def test_initial_check_constraints_reject_invalid_data(
    populated_connection: AsyncConnection, statement: str, constraint: str
) -> None:
    with pytest.raises(IntegrityError, match=constraint):
        await populated_connection.exec_driver_sql(statement)


@pytest.mark.asyncio
async def test_branch_snapshot_survives_parent_deletion(populated_connection: AsyncConnection) -> None:
    connection = populated_connection
    await connection.exec_driver_sql(
        """INSERT INTO conversations
               (id, workspace_id, title, title_source, branch_title_number, created_at, updated_at)
           SELECT '00000000000000000000000000000009', workspace_id, title,
                  'generated', 2, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
           FROM conversations"""
    )
    await connection.exec_driver_sql(
        """INSERT INTO conversation_threads
               (id, conversation_id, kind, forked_from_thread_id, inheritance_mode, inherited_through_sequence,
                last_sequence, model_snapshot, agent_snapshot, created_at, updated_at)
           SELECT '0000000000000000000000000000000c', '00000000000000000000000000000009',
                  'main', id, 'prefix', 1, 1, model_snapshot, agent_snapshot, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
           FROM conversation_threads"""
    )
    await connection.exec_driver_sql(
        """INSERT INTO conversation_entries
               (id, thread_id, source_entry_id, source_run_id, sequence, kind, data, created_at, updated_at)
           SELECT '0000000000000000000000000000000a', '0000000000000000000000000000000c',
                  id, run_id, sequence, kind, data, created_at, updated_at FROM conversation_entries"""
    )
    original = await connection.exec_driver_sql("SELECT data FROM conversation_entries WHERE run_id IS NOT NULL")
    original_data = original.scalar_one()

    # 原消息失效后，分支的有效历史仍然能独立读取。
    await connection.exec_driver_sql(
        "UPDATE conversation_entries SET superseded_at = CURRENT_TIMESTAMP WHERE run_id IS NOT NULL"
    )
    visible = await connection.exec_driver_sql("SELECT data FROM conversation_entries WHERE superseded_at IS NULL")
    assert visible.scalar_one() == original_data

    await connection.exec_driver_sql("DELETE FROM conversation_entries WHERE run_id IS NOT NULL")
    await connection.exec_driver_sql("DELETE FROM conversation_runs")
    await connection.exec_driver_sql("DELETE FROM conversation_threads WHERE id = '0000000000000000000000000000000b'")
    await connection.exec_driver_sql("DELETE FROM conversations WHERE id = '00000000000000000000000000000006'")
    branch = await connection.exec_driver_sql(
        """SELECT t.forked_from_thread_id, t.inheritance_mode, t.inherited_through_sequence,
                  c.branch_title_number, t.last_sequence
           FROM conversation_threads t JOIN conversations c ON c.id = t.conversation_id"""
    )
    assert branch.one() == (None, "prefix", 1, 2, 1)
    snapshot = await connection.exec_driver_sql(
        """SELECT run_id, sequence, data, superseded_at FROM conversation_entries
           WHERE thread_id = '0000000000000000000000000000000c'
             AND source_entry_id = '00000000000000000000000000000007'
             AND source_run_id = '00000000000000000000000000000008'"""
    )
    assert snapshot.one() == (None, 1, original_data, None)


@pytest.mark.asyncio
async def test_downgrade_preserves_rows_in_remaining_tables(
    project_config: Config, populated_connection: AsyncConnection
) -> None:
    def downgrade(connection: Connection) -> None:
        project_config.attributes["connection"] = connection
        command.downgrade(project_config, "-1")

    # PostgreSQL 发生约束错误后需要回滚到保存点，才能在外层事务中继续回退版本。
    for statement in (
        "DELETE FROM credentials",
        "DELETE FROM model_providers",
        "DELETE FROM workspaces",
        "DELETE FROM conversations",
        "DELETE FROM conversation_threads",
        "DELETE FROM conversation_runs",
    ):
        with pytest.raises(IntegrityError):
            async with populated_connection.begin_nested():
                await populated_connection.exec_driver_sql(statement)

    await populated_connection.run_sync(downgrade)
    result = await populated_connection.exec_driver_sql("SELECT kind, status, revision FROM conversation_runs")
    assert result.one() == ("chat", "queued", 1)
    await populated_connection.run_sync(downgrade)
    result = await populated_connection.exec_driver_sql("SELECT kind, last_sequence FROM conversation_threads")
    assert result.one() == ("main", 1)
    await populated_connection.run_sync(downgrade)
    result = await populated_connection.exec_driver_sql("SELECT title FROM conversations")
    assert result.scalar_one() == "测试会话"
    await populated_connection.run_sync(downgrade)
    result = await populated_connection.exec_driver_sql(
        "SELECT p.name, c.env_name FROM model_providers p JOIN credentials c ON p.credential_id = c.id"
    )
    assert result.one() == ("测试连接", "DEMO_TOKEN")
    await populated_connection.run_sync(downgrade)
    result = await populated_connection.exec_driver_sql("SELECT name FROM workspaces")
    assert result.scalar_one() == "测试工作区"
    await populated_connection.run_sync(downgrade)
    result = await populated_connection.exec_driver_sql("SELECT name FROM workspace_groups")
    assert result.scalar_one() == "测试分组"
    await populated_connection.run_sync(downgrade)
    await populated_connection.run_sync(downgrade)
    result = await populated_connection.exec_driver_sql("SELECT env_name FROM credentials")
    assert result.scalar_one() == "DEMO_TOKEN"


@pytest.mark.asyncio
async def test_initial_provider_can_explicitly_enable_anonymous_access(populated_connection: AsyncConnection) -> None:
    # 同一条语句切换认证方式并解绑凭据，避免产生违反约束的中间状态。
    await populated_connection.exec_driver_sql("UPDATE model_providers SET auth_type = 'none', credential_id = NULL")
    row = await populated_connection.exec_driver_sql(
        "SELECT p.auth_type, p.credential_id, p.enabled, m.remote_model_id FROM model_providers p "
        "JOIN models m ON m.provider_id = p.id"
    )
    assert row.one() == ("none", None, True, "demo-chat")
