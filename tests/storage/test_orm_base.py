"""验证 ORM 元数据、复合约束命名和 Alembic 对 SQLite 表结构的识别。"""

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    Table,
    UniqueConstraint,
    create_engine,
    inspect,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.schema import CreateTable

from app.storage.orm.base import Base


@pytest.fixture
def metadata() -> MetaData:
    # 复用应用的命名规则，避免测试表被注册到正式迁移使用的元数据中。
    return MetaData(naming_convention=Base.metadata.naming_convention)


@pytest.fixture
def messages(metadata: MetaData) -> Table:
    Table(
        "runs",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("conversation_id", Integer, primary_key=True),
    )
    return Table(
        "messages",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("conversation_id", Integer, nullable=False),
        Column("run_id", Integer, nullable=False),
        Column("sequence", Integer, nullable=False),
        Column("client_id", Integer, nullable=False),
        UniqueConstraint("conversation_id", "sequence"),
        UniqueConstraint("conversation_id", "client_id"),
        ForeignKeyConstraint(["run_id", "conversation_id"], ["runs.id", "runs.conversation_id"]),
        CheckConstraint("sequence > 0", name="sequence_positive"),
        Index(None, "run_id", "sequence"),
    )


def test_registry_uses_application_metadata() -> None:
    assert Base.registry.metadata is Base.metadata


def test_sqlite_schema_round_trip(messages: Table) -> None:
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            messages.metadata.create_all(connection)
            schema = inspect(connection)
            assert schema.get_pk_constraint(messages.name)["name"] == "pk_messages"
            assert {item["name"] for item in schema.get_unique_constraints(messages.name)} == {
                "uq_messages_conversation_id_sequence",
                "uq_messages_conversation_id_client_id",
            }
            assert [item["name"] for item in schema.get_indexes(messages.name)] == ["ix_messages_run_id_sequence"]
            assert [item["name"] for item in schema.get_check_constraints(messages.name)] == [
                "ck_messages_sequence_positive"
            ]
            assert [item["name"] for item in schema.get_foreign_keys(messages.name)] == [
                "fk_messages_run_id_conversation_id_runs_id_conversation_id"
            ]
            assert compare_metadata(MigrationContext.configure(connection), messages.metadata) == []
    finally:
        engine.dispose()


def test_postgresql_compound_constraints(messages: Table) -> None:
    ddl = str(CreateTable(messages).compile(dialect=postgresql.dialect()))
    assert "CONSTRAINT uq_messages_conversation_id_sequence UNIQUE" in ddl
    assert "CONSTRAINT uq_messages_conversation_id_client_id UNIQUE" in ddl
    assert "CONSTRAINT fk_messages_run_id_conversation_id_runs_id_conversation_id FOREIGN KEY" in ddl


def test_check_constraint_requires_a_short_name(metadata: MetaData) -> None:
    with pytest.raises(InvalidRequestError, match="constraint_name"):
        Table("invalid", metadata, Column("sequence", Integer), CheckConstraint("sequence > 0"))
