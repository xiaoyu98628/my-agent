"""验证 ORM 通用字段的组合、显式赋值和软删除时间的存取。"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid7

import pytest
import pytest_asyncio
from sqlalchemy import BigInteger, select, update
from sqlalchemy.orm import DeclarativeBase, Mapped

from app.config.database import DatabaseSettings
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseConstraintError
from app.storage.orm.mixins import (
    ArchivedAtMixin,
    CreatedAtMixin,
    DeletedAtMixin,
    PinnedAtMixin,
    RevisionMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)


class _Base(DeclarativeBase):
    pass


class _Event(UUIDPrimaryKeyMixin, CreatedAtMixin, _Base):
    __tablename__ = "test_events"


class _Note(UUIDPrimaryKeyMixin, TimestampMixin, _Base):
    __tablename__ = "test_notes"

    title: Mapped[str]


class _Folder(UUIDPrimaryKeyMixin, TimestampMixin, DeletedAtMixin, _Base):
    __tablename__ = "test_folders"


class _Link(UUIDPrimaryKeyMixin, DeletedAtMixin, _Base):
    __tablename__ = "test_links"


class _Versioned(UUIDPrimaryKeyMixin, RevisionMixin, _Base):
    __tablename__ = "test_versioned"
    __table_args__ = (RevisionMixin.revision_constraint(),)


class _Listed(
    RevisionMixin, DeletedAtMixin, TimestampMixin, ArchivedAtMixin, PinnedAtMixin, UUIDPrimaryKeyMixin, _Base
):
    # 故意反转继承顺序，只有显式 sort_order 才能维持约定的字段顺序。
    __tablename__ = "test_listed"
    __table_args__ = (RevisionMixin.revision_constraint(),)

    title: Mapped[str]


@pytest_asyncio.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    async with open_database(DatabaseSettings(data_dir=tmp_path)) as resource:
        async with resource.transaction() as session:
            connection = await session.connection()
            await connection.run_sync(_Base.metadata.create_all)
        yield resource


def test_mixins_only_add_selected_columns() -> None:
    events = _Base.metadata.tables["test_events"]
    notes = _Base.metadata.tables["test_notes"]
    assert list(events.columns.keys()) == ["id", "created_at"]
    assert list(notes.columns.keys()) == ["id", "title", "created_at", "updated_at"]
    assert events.c.created_at is not notes.c.created_at
    assert not events.c.created_at.nullable
    assert not notes.c.updated_at.nullable
    assert list(notes.primary_key.columns.keys()) == ["id"]


def test_deleted_at_does_not_require_timestamps() -> None:
    # 仅组合 TimestampMixin 和 DeletedAtMixin 无法发现后者意外继承了创建时间。
    links = _Base.metadata.tables["test_links"]
    assert set(links.columns.keys()) == {"id", "deleted_at"}
    assert links.c.deleted_at.nullable


def test_common_fields_follow_declared_order_even_when_mixins_are_reversed() -> None:
    listed = _Base.metadata.tables["test_listed"]
    assert list(listed.c.keys()) == [
        "id",
        "title",
        "pinned_at",
        "archived_at",
        "created_at",
        "updated_at",
        "deleted_at",
        "revision",
    ]
    assert listed.c.pinned_at.nullable and listed.c.archived_at.nullable


@pytest.mark.asyncio
async def test_revision_is_independent_of_timestamps_and_enforced_by_database(database: Database) -> None:
    table = _Base.metadata.tables["test_versioned"]
    assert list(table.columns.keys()) == ["id", "revision"]
    assert isinstance(table.c.revision.type, BigInteger)
    assert table.c.revision.server_default is not None
    assert not table.c.revision.nullable

    async with database.transaction() as session:
        session.add(_Versioned(id=uuid7()))
    for invalid in (0, -1, 1.5):
        with pytest.raises(DatabaseConstraintError):
            async with database.transaction() as session:
                await session.execute(update(_Versioned).values(revision=invalid))

    async with database.transaction() as session:
        assert (await session.scalars(select(_Versioned.revision))).one() == 1


@pytest.mark.asyncio
async def test_explicit_id_and_timestamps_survive_update(database: Database) -> None:
    created = datetime(2026, 1, 1, tzinfo=UTC)
    modified = created + timedelta(minutes=1)
    note_id = uuid7()
    async with database.transaction() as session:
        session.add(_Note(id=note_id, title="初稿", created_at=created, updated_at=created))

    async with database.transaction() as session:
        note = await session.get(_Note, note_id)
        assert note is not None
        assert note.created_at == note.updated_at == created
        note.title = "定稿"
        note.updated_at = modified

    async with database.transaction() as session:
        saved = (await session.scalars(select(_Note))).one()
        assert (saved.id, saved.title, saved.created_at, saved.updated_at) == (note_id, "定稿", created, modified)


@pytest.mark.asyncio
async def test_soft_delete_and_restore(database: Database) -> None:
    created = datetime(2026, 1, 1, tzinfo=UTC)
    deleted = created + timedelta(hours=1)
    restored = deleted + timedelta(hours=1)
    folder_id = uuid7()
    active = select(_Folder.id).where(_Folder.deleted_at.is_(None))
    async with database.transaction() as session:
        session.add(_Folder(id=folder_id, created_at=created, updated_at=created))

    async with database.transaction() as session:
        assert (await session.scalars(active)).one() == folder_id
        folder = await session.get(_Folder, folder_id)
        assert folder is not None
        folder.deleted_at = deleted
        folder.updated_at = deleted

    async with database.transaction() as session:
        assert not (await session.scalars(active)).all()
        stored = (await session.scalars(select(_Folder.deleted_at))).one()
        assert stored is not None and stored.tzinfo is UTC and stored == deleted
        await session.execute(
            update(_Folder).where(_Folder.id == folder_id).values(deleted_at=None, updated_at=restored)
        )

    async with database.transaction() as session:
        assert (await session.scalars(active)).one() == folder_id
        saved = await session.get(_Folder, folder_id)
        assert saved is not None
        assert (saved.created_at, saved.updated_at, saved.deleted_at) == (created, restored, None)
