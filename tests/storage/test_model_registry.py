"""验证应用模型的独立加载、注册清单和 SQLite、PostgreSQL 中实际创建的表结构。"""

import ast
import subprocess
import sys
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import CheckConstraint, Column, Integer, MetaData, Table, inspect
from sqlalchemy.engine import Connection
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

import app.bootstrap.model_registry as registry
from app.conversation.persistence.models import Conversation, ConversationEntry
from app.credentials.persistence.models import Credential
from app.model_provider.persistence.models import Model, Provider
from app.storage.database import Database
from app.storage.metadata import validate_model_metadata
from app.storage.orm.base import Base
from app.storage.orm.mixins import RevisionMixin
from app.workspace.persistence.models import Workspace, WorkspaceGroup
from tests.storage.schema_checks import ORM_TABLES

_MODELS = (Credential, WorkspaceGroup, Provider, Workspace, Conversation, Model, ConversationEntry)


def test_storage_core_has_no_application_or_domain_imports() -> None:
    # Alembic 的 env.py 是独立装配入口，迁移脚本也不属于存储核心。
    root = Path(__file__).resolve().parents[2] / "app" / "storage"
    forbidden = {"bootstrap", "conversation", "credentials", "model_provider", "workspace", "inference", "stdio"}
    violations: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if "migrations" in path.relative_to(root).parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [f"{node.module}.{alias.name}" for alias in node.names]
            else:
                continue
            for module in modules:
                package, _, rest = module.partition(".")
                if package == "app" and rest.partition(".")[0] in forbidden:
                    violations.append(f"{path.relative_to(root)}:{node.lineno} 导入了 {module}")
    assert not violations, "\n".join(violations)


@pytest.mark.parametrize("first", ["registry", "provider", "credentials", "workspace", "conversation"])
@pytest.mark.parametrize("first", ["registry", "provider", "credentials", "workspace"])
def test_registry_loads_all_tables_in_a_fresh_interpreter(tmp_path: Path, first: str) -> None:
    # pytest 收集测试时已经导入业务模型，需要新进程来检验注册入口的独立性。
    script = """
import sys
sys.path.insert(0, sys.argv[1])
from app.storage.metadata import validate_model_metadata
from app.storage.orm.base import Base
assert not Base.metadata.tables
if sys.argv[2] == "provider":
    from app.model_provider.persistence.models import Provider
    assert "app.credentials.persistence.models" not in sys.modules
elif sys.argv[2] == "credentials":
    from app.credentials.service import CredentialService
    assert "app.model_provider.persistence.models" not in sys.modules
elif sys.argv[2] == "workspace":
    from app.workspace.service import WorkspaceService
    assert "app.model_provider.persistence.models" not in sys.modules
    assert "app.credentials.persistence.models" not in sys.modules
elif sys.argv[2] == "conversation":
    from app.conversation.persistence.models import Conversation, ConversationEntry
    assert "app.workspace.persistence.models" not in sys.modules
from app.bootstrap.model_registry import load_model_metadata
metadata = load_model_metadata()
assert metadata is Base.metadata
assert load_model_metadata() is metadata
assert [table.key for table in metadata.sorted_tables] == sys.argv[3:]
(fk,) = metadata.tables["model_providers"].c.credential_id.foreign_keys
assert fk.column is metadata.tables["credentials"].c.id
assert fk.ondelete == "RESTRICT"
(fk,) = metadata.tables["conversations"].c.workspace_id.foreign_keys
assert fk.column is metadata.tables["workspaces"].c.id
assert fk.ondelete == "RESTRICT"
"""
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, str(root), first, *ORM_TABLES],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_registry_returns_the_original_mapped_tables() -> None:
    metadata = registry.load_model_metadata()
    assert metadata is Base.registry.metadata is Base.metadata
    for model, name in zip(_MODELS, ORM_TABLES, strict=True):
        assert inspect(model).local_table is metadata.tables[name]
    assert {mapper.class_ for mapper in Base.registry.mappers} == set(_MODELS)


def test_every_versioned_model_declares_its_own_table_check() -> None:
    # 列级 CHECK 在 ORM 直接建表时有效，但可能在 Alembic 生成 Python 脚本时遗漏。
    for mapper in Base.registry.mappers:
        if not issubclass(mapper.class_, RevisionMixin):
            continue
        table = mapper.local_table
        assert isinstance(table, Table)
        name = f"ck_{table.name}_revision_valid"
        checks = [c for c in table.constraints if isinstance(c, CheckConstraint) and c.name == name]
        assert len(checks) == 1, name
        assert checks[0].table is table
        assert not table.c.revision.constraints


@pytest.mark.parametrize("table_name", ORM_TABLES)
def test_registered_table_and_all_columns_have_comments(table_name: str) -> None:
    # 独立检查 ORM 声明，避免迁移和 ORM 同时遗漏同一条备注却仍然比较相等。
    table = registry.load_model_metadata().tables[table_name]
    assert table.comment and table.comment.strip(), f"{table_name} 缺少表备注"
    for column in table.columns:
        assert column.comment and column.comment.strip(), f"{table_name}.{column.name} 缺少字段备注"


@pytest.mark.parametrize(
    ("models", "message"),
    [
        ((), "不能为空"),
        ((Credential, Credential), "重复声明.*credentials"),
        ((Base,), "Base.registry"),
    ],
)
def test_rejects_invalid_model_list(models: tuple[type[Base], ...], message: str) -> None:
    with pytest.raises(RuntimeError, match=message):
        validate_model_metadata(models)


@pytest.mark.parametrize(("omitted", "name"), list(zip(_MODELS, ORM_TABLES, strict=True)))
def test_rejects_missing_model(omitted: type[Base], name: str) -> None:
    with pytest.raises(RuntimeError, match=name):
        validate_model_metadata([model for model in _MODELS if model is not omitted])


def test_rejects_another_mapper_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    class OtherBase(DeclarativeBase):
        pass

    class Other(OtherBase):
        __tablename__ = "other"
        id: Mapped[int] = mapped_column(primary_key=True)

    # 在装配入口模拟误注册其他基类的模型，不污染生产映射。
    monkeypatch.setattr(registry, "_ORM_MODELS", (Other,))
    with pytest.raises(RuntimeError, match="Other .*Base.registry"):
        registry.load_model_metadata()


def test_rejects_same_table_name_in_another_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    # 使用隔离的基类，避免异常路径测试污染应用元数据和后续数据库用例。
    class TestBase(DeclarativeBase):
        pass

    class WrongTable(TestBase):
        __tablename__ = "sample"
        metadata = MetaData()
        id: Mapped[int] = mapped_column(primary_key=True)

    Table("sample", TestBase.metadata, Column("id", Integer, primary_key=True))
    monkeypatch.setattr("app.storage.metadata.Base", TestBase)
    monkeypatch.setattr(registry, "_ORM_MODELS", (WrongTable,))
    with pytest.raises(RuntimeError, match="WrongTable .*Base.metadata"):
        registry.load_model_metadata()


def _check_schema(connection: Connection) -> None:
    schema = inspect(connection)
    metadata = registry.load_model_metadata()
    if connection.dialect.name == "postgresql":
        # PostgreSQL 的普通表枚举不含临时表，只检查当前连接可见的临时对象。
        assert set(schema.get_temp_table_names()) == set(ORM_TABLES)
    else:
        assert connection.dialect.name == "sqlite"
        assert set(schema.get_table_names()) == set(ORM_TABLES)
        assert compare_metadata(MigrationContext.configure(connection), metadata) == []

    for name in ORM_TABLES:
        assert {column["name"] for column in schema.get_columns(name)} == set(metadata.tables[name].columns.keys())
        primary_key = schema.get_pk_constraint(name)
        assert primary_key["constrained_columns"] == ["id"]
        assert primary_key["name"] == f"pk_{name}"

    # 这三个字段只在 mapped_column 中声明备注，类型与可空性由 Mapped[int | None] 推导。
    for table, names in (("credentials", ("format_version",)), ("models", ("context_window", "max_output_tokens"))):
        columns = {column["name"]: column for column in schema.get_columns(table)}
        for name in names:
            assert isinstance(columns[name]["type"], Integer)
            assert columns[name]["nullable"]

    assert schema.get_foreign_keys("credentials") == []
    for name, column, parent in (
        ("model_providers", "credential_id", "credentials"),
        ("models", "provider_id", "model_providers"),
        ("workspaces", "group_id", "workspace_groups"),
        ("conversations", "workspace_id", "workspaces"),
        ("conversation_entries", "conversation_id", "conversations"),
    ):
        (foreign_key,) = schema.get_foreign_keys(name)
        assert foreign_key["constrained_columns"] == [column]
        assert foreign_key["referred_table"] == parent
        assert foreign_key["referred_columns"] == ["id"]
        assert foreign_key["name"] == f"fk_{name}_{column}_{parent}_id"


@pytest.mark.asyncio
async def test_database_contains_registered_tables_and_foreign_keys(database: Database) -> None:
    async with database.transaction() as session:
        connection = await session.connection()
        await connection.run_sync(_check_schema)
