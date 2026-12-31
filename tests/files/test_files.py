"""验证具名文件的元数据、共享物理对象、事务回滚和并发删除保护。"""

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from uuid import UUID, uuid7

import pytest
from sqlalchemy import delete, insert, select, update

from app.bootstrap.model_registry import load_model_metadata
from app.config.database import DatabaseSettings
from app.files.persistence.models import File, FileObject
from app.storage.constraints import is_sqlite_foreign_key_error, named_constraint
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseConstraintError
from app.storage.migration import ensure_database_schema

pytestmark = pytest.mark.asyncio

_CREATED = datetime(2026, 12, 31, 10, 0, tzinfo=timezone(timedelta(hours=8)))
_CONTENT = b"# README"


async def _create_object(database: Database) -> UUID:
    identity = uuid7()
    async with database.transaction() as session:
        session.add(
            FileObject(
                id=identity,
                storage_key=f"v1/{identity.hex[-4:-2]}/{identity.hex[-2:]}/{identity.hex}",
                status="ready",
                sha256=sha256(_CONTENT).digest(),
                size_bytes=len(_CONTENT),
                created_at=_CREATED,
                updated_at=_CREATED,
            )
        )
    return identity


def _file(object_id: UUID, name: str = "说明.md", media_type: str = "text/markdown") -> File:
    return File(id=uuid7(), object_id=object_id, name=name, media_type=media_type, created_at=_CREATED)


def _assert_object_reference_error(error: DatabaseConstraintError, *, deleting: bool) -> None:
    if is_sqlite_foreign_key_error(error, allow_restrict=deleting):
        return
    constraint = named_constraint(error)
    assert constraint is not None
    assert constraint.kind in ("foreign_key", "restrict")
    assert (constraint.table, constraint.name) == ("files", "fk_files_object_id_file_objects_id")


async def test_independent_files_share_content_even_with_identical_metadata(database: Database) -> None:
    object_id = await _create_object(database)
    first, repeated = _file(object_id), _file(object_id)
    plain = _file(object_id, "说明.txt", "text/plain")
    async with database.transaction() as session:
        session.add_all([first, repeated, plain])

    async with database.transaction() as session:
        rows = (await session.execute(select(File, FileObject).join(FileObject))).all()
        assert len(rows) == 3
        assert {(file.id, file.name, file.media_type) for file, _ in rows} == {
            (first.id, "说明.md", "text/markdown"),
            (repeated.id, "说明.md", "text/markdown"),
            (plain.id, "说明.txt", "text/plain"),
        }
        for file, obj in rows:
            assert file.object_id == obj.id == object_id
            assert obj.size_bytes == len(_CONTENT) and obj.sha256 == sha256(_CONTENT).digest()
            assert file.created_at == _CREATED and file.created_at.tzinfo is UTC

        await session.execute(
            update(FileObject)
            .where(FileObject.id == object_id)
            .values(status="unavailable", last_error_code="object_missing")
        )

    async with database.transaction() as session:
        result = await session.execute(select(File.id, FileObject.status).join(FileObject))
        assert {key: status for key, status in result} == {file.id: "unavailable" for file in (first, repeated, plain)}


async def test_file_metadata_accepts_media_type_boundaries_and_dotfiles(database: Database) -> None:
    object_id = await _create_object(database)
    cases = [
        (".gitignore", "text/plain"),
        ("README", "a/b"),
        ("标志.v2.svg", "image/svg+xml"),
        ("data.bin", "a" * 127 + "/" + "b" * 127),
    ]
    async with database.transaction() as session:
        session.add_all([_file(object_id, name, media_type) for name, media_type in cases])
    async with database.transaction() as session:
        result = await session.execute(select(File.name, File.media_type))
        assert {(name, media_type) for name, media_type in result} == set(cases)


@pytest.mark.parametrize("column", ["id", "object_id", "name", "media_type", "created_at"])
async def test_file_columns_are_required(database: Database, column: str) -> None:
    object_id = await _create_object(database)
    values: dict[str, object] = {
        "id": uuid7(),
        "object_id": object_id,
        "name": "说明.md",
        "media_type": "text/markdown",
        "created_at": _CREATED,
    }
    values[column] = None
    with pytest.raises(DatabaseConstraintError) as failed:
        async with database.transaction() as session:
            await session.execute(insert(File).values(values))
    assert column in str(failed.value.driver_exception)


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("name", ""),
        ("name", "  "),
        ("name", "."),
        ("name", ".."),
        ("name", " notes.txt"),
        ("name", "notes.txt "),
        ("media_type", ""),
        ("media_type", "text"),
        ("media_type", "/plain"),
        ("media_type", "text/"),
        ("media_type", "text/plain/extra"),
        ("media_type", "TEXT/plain"),
        ("media_type", "image/PNG"),
        ("media_type", " text/plain"),
        ("media_type", "text/plain "),
        ("media_type", "text/pl ain"),
        ("media_type", "text/plain;charset=utf-8"),
        pytest.param("media_type", "a" * 127 + "/" + "b" * 128, id="media-type-256"),
    ],
)
async def test_invalid_metadata_rolls_back_the_whole_registration(database: Database, column: str, value: str) -> None:
    object_id = await _create_object(database)
    invalid = _file(object_id, name=value) if column == "name" else _file(object_id, media_type=value)
    with pytest.raises(DatabaseConstraintError) as failed:
        async with database.transaction() as session:
            session.add(_file(object_id))
            await session.flush()
            session.add(invalid)
    assert f"ck_files_{column}_valid" in str(failed.value.driver_exception)
    async with database.transaction() as session:
        assert (await session.scalars(select(File.id))).all() == []
        assert await session.get(FileObject, object_id) is not None


async def test_file_requires_an_existing_object(database: Database) -> None:
    with pytest.raises(DatabaseConstraintError) as failed:
        async with database.transaction() as session:
            session.add(_file(uuid7()))
    _assert_object_reference_error(failed.value, deleting=False)


async def test_object_is_protected_until_last_file_is_removed(database: Database) -> None:
    object_id = await _create_object(database)
    first, second = _file(object_id), _file(object_id)
    async with database.transaction() as session:
        session.add_all([first, second])
    async with database.transaction() as session:
        await session.execute(delete(File).where(File.id == first.id))

    remove = delete(FileObject).where(FileObject.id == object_id)
    with pytest.raises(DatabaseConstraintError) as failed:
        async with database.transaction() as session:
            await session.execute(remove)
    _assert_object_reference_error(failed.value, deleting=True)

    async with database.transaction() as session:
        assert (await session.scalars(select(File.id).where(File.object_id == object_id))).all() == [second.id]
        await session.execute(delete(File).where(File.id == second.id))
        assert (await session.execute(remove.returning(FileObject.id))).scalar_one() == object_id


async def test_concurrent_registration_and_object_deletion_cannot_orphan_a_file(
    startup_settings: DatabaseSettings,
) -> None:
    # 只验证外键的最后一道保护。使用两个独立连接池，避免单连接池提前串行化。
    async with open_database(startup_settings) as writer, open_database(startup_settings) as cleaner:
        await ensure_database_schema(writer, metadata=load_model_metadata())
        object_id = await _create_object(writer)
        file = _file(object_id)
        file_id = file.id
        start = asyncio.Barrier(2)

        async def commit(database: Database, *, deleting: bool) -> bool:
            try:
                async with database.transaction() as session:
                    await session.connection()
                    await start.wait()
                    if deleting:
                        removed = await session.execute(
                            delete(FileObject).where(FileObject.id == object_id).returning(FileObject.id)
                        )
                        assert removed.scalar_one() == object_id
                    else:
                        session.add(file)
            except DatabaseConstraintError as error:
                _assert_object_reference_error(error, deleting=deleting)
                return False
            return True

        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            registration = tasks.create_task(commit(writer, deleting=False))
            deletion = tasks.create_task(commit(cleaner, deleting=True))

        assert registration.result() != deletion.result()
        async with writer.transaction() as session:
            saved = await session.get(File, file_id)
            obj = await session.get(FileObject, object_id)
            if registration.result():
                assert saved is not None and obj is not None and saved.object_id == obj.id
            else:
                assert saved is obj is None
