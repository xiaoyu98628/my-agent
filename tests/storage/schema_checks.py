"""为 ORM、迁移和启动测试提供表清单、外键和数据库版本检查。"""

from sqlalchemy import MetaData
from sqlalchemy.engine import Inspector

from app.storage.database import Database
from app.storage.schema import load_migration_history, read_schema_version

# 按当前模型依赖排序，与已发布迁移的固定历史顺序分别维护。
ORM_TABLES = (
    "credentials",
    "file_objects",
    "file_store_metadata",
    "workspace_groups",
    "files",
    "model_providers",
    "workspaces",
    "conversations",
    "models",
    "conversation_threads",
    "conversation_runs",
    "conversation_entries",
    "conversation_run_attempts",
    "conversation_run_steps",
    "conversation_context_compactions",
)


def check_foreign_keys(inspector: Inspector, metadata: MetaData) -> None:
    """核对单列和联合外键的列顺序、目标、约束名称及删除行为。"""
    expected: dict[str, dict[tuple[str, ...], tuple[str, tuple[str, ...], str | None]]] = {
        "files": {("object_id",): ("file_objects", ("id",), "RESTRICT")},
        "model_providers": {("credential_id",): ("credentials", ("id",), "RESTRICT")},
        "models": {("provider_id",): ("model_providers", ("id",), "RESTRICT")},
        "workspaces": {("group_id",): ("workspace_groups", ("id",), "SET NULL")},
        "conversations": {("workspace_id",): ("workspaces", ("id",), "RESTRICT")},
        "conversation_threads": {
            ("conversation_id",): ("conversations", ("id",), "RESTRICT"),
            ("forked_from_thread_id",): ("conversation_threads", ("id",), "SET NULL"),
            ("conversation_id", "parent_thread_id"): ("conversation_threads", ("conversation_id", "id"), None),
        },
        "conversation_runs": {
            ("conversation_id", "thread_id"): ("conversation_threads", ("conversation_id", "id"), "RESTRICT"),
            ("conversation_id", "parent_run_id"): ("conversation_runs", ("conversation_id", "id"), "RESTRICT"),
        },
        "conversation_entries": {
            ("thread_id",): ("conversation_threads", ("id",), "RESTRICT"),
            ("thread_id", "run_id"): ("conversation_runs", ("thread_id", "id"), "RESTRICT"),
        },
        "conversation_run_attempts": {("run_id",): ("conversation_runs", ("id",), "RESTRICT")},
        "conversation_run_steps": {
            ("run_id", "attempt_id"): ("conversation_run_attempts", ("run_id", "id"), "RESTRICT"),
            ("run_id", "parent_step_id"): ("conversation_run_steps", ("run_id", "id"), "RESTRICT"),
            ("run_id", "operation_id", "retry_of_step_id"): (
                "conversation_run_steps",
                ("run_id", "operation_id", "id"),
                "RESTRICT",
            ),
        },
        "conversation_context_compactions": {
            ("step_id",): ("conversation_run_steps", ("id",), "RESTRICT"),
            ("through_step_id",): ("conversation_run_steps", ("id",), "RESTRICT"),
            ("thread_id",): ("conversation_threads", ("id",), "RESTRICT"),
            ("thread_id", "entry_sequence"): ("conversation_entries", ("thread_id", "sequence"), "RESTRICT"),
            ("thread_id", "through_sequence"): ("conversation_entries", ("thread_id", "sequence"), "RESTRICT"),
            ("thread_id", "scope", "base_compaction_id"): (
                "conversation_context_compactions",
                ("thread_id", "scope", "id"),
                "RESTRICT",
            ),
        },
    }
    explicit_names: dict[tuple[str, tuple[str, ...]], str] = {
        ("conversation_threads", ("conversation_id", "parent_thread_id")): "fk_conversation_threads_parent",
        ("conversation_runs", ("conversation_id", "thread_id")): "fk_conversation_runs_thread",
        ("conversation_runs", ("conversation_id", "parent_run_id")): "fk_conversation_runs_parent",
        ("conversation_entries", ("thread_id", "run_id")): "fk_conversation_entries_run",
        ("conversation_run_steps", ("run_id", "attempt_id")): "fk_conversation_run_steps_attempt",
        ("conversation_run_steps", ("run_id", "parent_step_id")): "fk_conversation_run_steps_parent",
        ("conversation_run_steps", ("run_id", "operation_id", "retry_of_step_id")): "fk_conversation_run_steps_retry",
        ("conversation_context_compactions", ("step_id",)): "fk_conversation_context_compactions_step",
        ("conversation_context_compactions", ("through_step_id",)): "fk_conversation_context_compactions_through_step",
        (
            "conversation_context_compactions",
            ("thread_id", "entry_sequence"),
        ): "fk_conversation_context_compactions_entry",
        ("conversation_context_compactions", ("thread_id", "through_sequence")): (
            "fk_conversation_context_compactions_boundary"
        ),
        ("conversation_context_compactions", ("thread_id", "scope", "base_compaction_id")): (
            "fk_conversation_context_compactions_base"
        ),
    }
    # PostgreSQL 方言会截短按命名规则生成的长约束名。
    preparer = inspector.bind.dialect.identifier_preparer
    for table in ORM_TABLES:
        targets = expected.get(table, {})
        keys = inspector.get_foreign_keys(table)
        declared = {tuple(fk.column_keys): fk for fk in metadata.tables[table].foreign_key_constraints}
        assert len(keys) == len(declared) == len(targets)
        assert {tuple(key["constrained_columns"]) for key in keys} == set(declared) == set(targets)
        for key in keys:
            columns = tuple(key["constrained_columns"])
            parent, referred, on_delete = targets[columns]
            name = explicit_names.get((table, columns), f"fk_{table}_{columns[0]}_{parent}_id")
            assert declared[columns].name == name
            assert key["name"] == preparer.format_constraint(declared[columns])
            assert key["referred_table"] == parent
            assert tuple(key["referred_columns"]) == referred
            assert key.get("options", {}).get("ondelete") == on_delete


async def check_schema_version(database: Database) -> None:
    """检查测试库是否已经达到当前迁移版本，不触发自动升级。"""
    history = await load_migration_history()
    async with database.transaction() as session:
        connection = await session.connection()
        version = await connection.run_sync(read_schema_version, history)
        version.require_current()
