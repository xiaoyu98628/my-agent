"""验证文件对象的状态约束、回收计划、删除重试与同内容并发写入。"""

import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid7

import pytest
from sqlalchemy import insert, select, update

from app.bootstrap.model_registry import load_model_metadata
from app.config.database import DatabaseSettings
from app.files.persistence.models import FileObject
from app.storage.constraints import NamedConstraint, is_sqlite_unique_error, named_constraint
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseConstraintError
from app.storage.migration import ensure_database_schema

pytestmark = pytest.mark.asyncio

_START = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
_EXPIRES = _START + timedelta(minutes=5)
_GC = _START + timedelta(days=1)
_DIGEST = sha256(b"").digest()
_LEASE = {"lease_token": UUID(int=1), "lease_expires_at": _EXPIRES}
_READY = {"status": "ready", "sha256": _DIGEST, "size_bytes": 0}


def _staging() -> FileObject:
    identity = uuid7()
    return FileObject(
        id=identity,
        storage_key=f"v1/{identity.hex[-4:-2]}/{identity.hex[-2:]}/{identity.hex}",
        status="staging",
        lease_token=uuid7(),
        lease_expires_at=_EXPIRES,
        created_at=_START,
        updated_at=_START,
    )


async def test_ready_object_can_cancel_gc_and_release_digest_when_unavailable(database: Database) -> None:
    original = _staging()
    async with database.transaction() as session:
        session.add(original)
        await session.flush()
        assert (original.revision, original.delete_attempts) == (1, 0)
        assert original.sha256 is original.size_bytes is original.gc_after is original.last_error_code is None
        original.status = "ready"
        original.sha256, original.size_bytes = _DIGEST, 0
        original.lease_token = original.lease_expires_at = None
        original.gc_after = _GC

    async with database.transaction() as session:
        row = (await session.scalars(select(FileObject))).one()
        assert (row.id, row.storage_key, row.status) == (original.id, original.storage_key, "ready")
        assert (row.sha256, row.size_bytes, row.gc_after) == (_DIGEST, 0, _GC)
        assert row.gc_after is not None and row.gc_after.tzinfo is UTC
        row.gc_after = None

    async with database.transaction() as session:
        row = (await session.scalars(select(FileObject))).one()
        assert row.gc_after is None
        row.status = "unavailable"
        row.last_error_code = "object_missing"
        row.gc_after = _GC
        await session.flush()
        # 旧对象仍可被业务记录引用，新内容应能以独立存储键重新发布。
        await session.execute(
            insert(FileObject).values(id=uuid7(), storage_key="new", created_at=_START, updated_at=_START, **_READY)
        )

    async with database.transaction() as session:
        rows = (await session.scalars(select(FileObject).where(FileObject.sha256 == _DIGEST))).all()
        assert {(row.status, row.last_error_code) for row in rows} == {
            ("unavailable", "object_missing"),
            ("ready", None),
        }


@pytest.mark.parametrize("has_content", [False, True], ids=["abandoned-upload", "complete-object"])
async def test_deletion_claim_and_retry_preserve_content(database: Database, has_content: bool) -> None:
    obj = _staging()
    if has_content:
        obj.status = "ready"
        obj.sha256, obj.size_bytes = _DIGEST, 0
        obj.lease_token = obj.lease_expires_at = None
        obj.gc_after = _GC
    async with database.transaction() as session:
        session.add(obj)
        await session.flush()
        obj.status = "deleting"
        obj.lease_token = obj.lease_expires_at = None
        obj.gc_after = _GC

    first_token = uuid7()
    async with database.transaction() as session:
        pending = (await session.scalars(select(FileObject))).one()
        assert (pending.status, pending.gc_after, pending.delete_attempts) == ("deleting", _GC, 0)
        pending.lease_token, pending.lease_expires_at = first_token, _GC + timedelta(minutes=5)
        pending.gc_after = None
        pending.delete_attempts += 1

    retry_at = _GC + timedelta(minutes=10)
    async with database.transaction() as session:
        claimed = (await session.scalars(select(FileObject))).one()
        assert (claimed.lease_token, claimed.delete_attempts, claimed.gc_after) == (first_token, 1, None)
        claimed.lease_token = claimed.lease_expires_at = None
        claimed.last_error_code = "delete_failed"
        claimed.gc_after = retry_at

    async with database.transaction() as session:
        retry = (await session.scalars(select(FileObject))).one()
        assert (retry.gc_after, retry.last_error_code, retry.delete_attempts) == (retry_at, "delete_failed", 1)
        retry.lease_token, retry.lease_expires_at = uuid7(), retry_at + timedelta(minutes=5)
        retry.gc_after = None
        retry.delete_attempts += 1

    async with database.transaction() as session:
        saved = (await session.scalars(select(FileObject))).one()
        assert saved.lease_token is not None and saved.lease_token != first_token
        assert saved.delete_attempts == 2 and saved.gc_after is None
        expected = (_DIGEST, 0) if has_content else (None, None)
        assert (saved.sha256, saved.size_bytes) == expected
        # 已进入删除流程的旧对象不再占用可用摘要。
        await session.execute(
            insert(FileObject).values(id=uuid7(), storage_key="replacement", created_at=_GC, updated_at=_GC, **_READY)
        )


@pytest.mark.parametrize(
    ("fields", "constraint"),
    [
        ({"status": "unknown"}, None),
        ({"status": "staging"}, "lease_state"),
        ({"status": "staging", "lease_token": UUID(int=1)}, "lease"),
        ({"status": "staging", **_LEASE, "lease_expires_at": _START}, "lease"),
        ({"status": "staging", **_LEASE, "gc_after": _GC}, "gc"),
        ({"status": "staging", **_LEASE, "last_error_code": "failed"}, "error_state"),
        ({**_READY, "status": "staging", **_LEASE}, "content"),
        ({**_READY, "sha256": None}, "content"),
        ({**_READY, "size_bytes": None}, "content"),
        ({**_READY, "sha256": _DIGEST[:-1]}, "sha256_length"),
        ({**_READY, "size_bytes": -1}, "size_bytes"),
        ({**_READY, "storage_key": ""}, "storage_key"),
        ({**_READY, "storage_key": " leading"}, "storage_key"),
        ({**_READY, "storage_key": "trailing "}, "storage_key"),
        ({**_READY, "lease_expires_at": _EXPIRES}, "lease"),
        ({**_READY, **_LEASE}, "lease_state"),
        ({**_READY, "delete_attempts": 1}, "delete_state"),
        ({**_READY, "last_error_code": "failed"}, "error_state"),
        ({**_READY, "status": "unavailable"}, "error_state"),
        ({**_READY, "status": "unavailable", "last_error_code": "  "}, "last_error_code"),
        ({"status": "unavailable", "last_error_code": "missing"}, "content"),
        ({"status": "deleting"}, "gc"),
        ({"status": "deleting", "gc_after": _GC, "sha256": _DIGEST}, "content"),
        ({"status": "deleting", "gc_after": _GC, "size_bytes": 0}, "content"),
        ({"status": "deleting", **_LEASE}, "delete_state"),
        ({"status": "deleting", **_LEASE, "delete_attempts": 1, "gc_after": _GC}, "gc"),
        ({"status": "deleting", "gc_after": _GC, "delete_attempts": -1}, "delete_attempts"),
    ],
)
async def test_invalid_file_object_is_rejected(
    database: Database, fields: dict[str, object], constraint: str | None
) -> None:
    values = {"id": uuid7(), "storage_key": "key", "created_at": _START, "updated_at": _START, **fields}
    with pytest.raises(DatabaseConstraintError) as failed:
        async with database.transaction() as session:
            await session.execute(insert(FileObject).values(values))
    if constraint is not None:
        assert f"ck_file_objects_{constraint}_valid" in str(failed.value.driver_exception)


async def test_storage_key_stays_unique_across_states(database: Database) -> None:
    obj = _staging()
    async with database.transaction() as session:
        session.add(obj)

    with pytest.raises(DatabaseConstraintError) as failed:
        async with database.transaction() as session:
            await session.execute(
                insert(FileObject).values(
                    id=uuid7(), storage_key=obj.storage_key, created_at=_START, updated_at=_START, **_READY
                )
            )
    error = failed.value
    assert is_sqlite_unique_error(error, columns=("file_objects.storage_key",)) or named_constraint(error) == (
        NamedConstraint("unique", "file_objects", "uq_file_objects_storage_key")
    )


async def test_two_writers_can_publish_only_one_ready_object_per_digest(startup_settings: DatabaseSettings) -> None:
    # 两个独立连接池同时提交相同摘要，避免 SQLite 单连接池提前串行化。
    async with open_database(startup_settings) as first, open_database(startup_settings) as second:
        await ensure_database_schema(first, metadata=load_model_metadata())
        left, right = _staging(), _staging()
        async with first.transaction() as session:
            session.add_all([left, right])

        start = asyncio.Barrier(2)

        async def publish(database: Database, obj: FileObject) -> UUID | None:
            try:
                async with database.transaction() as session:
                    await session.connection()
                    await start.wait()
                    result = await session.execute(
                        update(FileObject)
                        .where(
                            FileObject.id == obj.id,
                            FileObject.status == "staging",
                            FileObject.lease_token == obj.lease_token,
                        )
                        .values(lease_token=None, lease_expires_at=None, revision=FileObject.revision + 1, **_READY)
                        .returning(FileObject.id)
                    )
                    return result.scalar_one()
            except DatabaseConstraintError as error:
                assert is_sqlite_unique_error(error, columns=("file_objects.sha256",)) or named_constraint(error) == (
                    NamedConstraint("unique", "file_objects", "uq_file_objects_ready_sha256")
                )
                return None

        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            left_task = group.create_task(publish(first, left))
            right_task = group.create_task(publish(second, right))

        async with first.transaction() as session:
            rows = (await session.scalars(select(FileObject))).all()
            (winner,) = [row for row in rows if row.status == "ready"]
            (pending,) = [row for row in rows if row.status == "staging"]
            assert {left_task.result(), right_task.result()} == {winner.id, None}
            assert (winner.sha256, winner.size_bytes, winner.revision) == (_DIGEST, 0, 2)
            assert winner.lease_token is winner.lease_expires_at is None
            original = left if pending.id == left.id else right
            assert pending.sha256 is pending.size_bytes is None
            assert (pending.lease_token, pending.lease_expires_at, pending.revision) == (
                original.lease_token,
                _EXPIRES,
                1,
            )
