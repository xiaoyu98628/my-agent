"""验证执行尝试的编号、启动来源、等待恢复、租约、终态和同一任务内的并发互斥。"""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid7

import pytest
from sqlalchemy import delete, insert, select, update

from app.bootstrap.model_registry import load_model_metadata
from app.config.database import DatabaseSettings
from app.conversation.persistence.models import ConversationRun, ConversationRunAttempt
from app.conversation.run_data import AttemptStartReason, AttemptStatus, RunWaitReason
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseConstraintError
from app.storage.migration import ensure_database_schema
from tests.conversation.factories import create_conversation, make_run

pytestmark = pytest.mark.asyncio

_START = datetime(2026, 12, 30, 10, 0, tzinfo=UTC)
_MINUTE = timedelta(minutes=1)
_FAILURE = {"error_code": "model.timeout", "error_message": "模型响应超时"}


async def _create_run(database: Database) -> ConversationRun:
    thread = await create_conversation(database)
    run = make_run(thread)
    run.status = "running"
    run.started_at = _START
    async with database.transaction() as session:
        session.add(run)
    return run


def _running_attempt(
    run_id: UUID,
    *,
    number: int = 1,
    reason: AttemptStartReason = "initial",
    checkpoint: str | None = None,
    started_at: datetime = _START,
) -> ConversationRunAttempt:
    return ConversationRunAttempt(
        id=uuid7(),
        run_id=run_id,
        attempt_no=number,
        start_reason=reason,
        resume_checkpoint_id=checkpoint,
        status="running",
        lease_token=uuid7(),
        lease_expires_at=started_at + _MINUTE,
        started_at=started_at,
        created_at=started_at,
        updated_at=started_at,
    )


@pytest.mark.parametrize("reason", ["approval", "user_input", "child_runs"])
async def test_wait_releases_lease_and_resume_reuses_the_attempt(database: Database, reason: RunWaitReason) -> None:
    run = await _create_run(database)
    attempt = _running_attempt(run.id, number=2, reason="recovery", checkpoint="root:before-restart")
    original_token = attempt.lease_token
    async with database.transaction() as session:
        session.add(attempt)
        await session.flush()
        assert attempt.revision == 1
        attempt.status = "waiting"
        attempt.lease_token = attempt.lease_expires_at = None
        attempt.revision += 1
        await session.execute(
            update(ConversationRun)
            .where(ConversationRun.id == run.id)
            .values(
                status="waiting",
                wait_reason=reason,
            )
        )

    new_token = uuid7()
    async with database.transaction() as session:
        waiting = (await session.scalars(select(ConversationRunAttempt))).one()
        assert waiting.status == "waiting" and waiting.lease_token is None and waiting.lease_expires_at is None
        waiting.status = "running"
        waiting.lease_token = new_token
        waiting.lease_expires_at = _START + 5 * _MINUTE
        waiting.revision += 1
        await session.execute(
            update(ConversationRun)
            .where(ConversationRun.id == run.id)
            .values(
                status="running",
                wait_reason=None,
            )
        )

    async with database.transaction() as session:
        # 旧执行者在恢复后仍可能发回心跳，写入方必须把租约令牌放入更新条件。
        stale = await session.execute(
            update(ConversationRunAttempt)
            .where(ConversationRunAttempt.id == attempt.id, ConversationRunAttempt.lease_token == original_token)
            .values(lease_expires_at=_START + 10 * _MINUTE)
            .returning(ConversationRunAttempt.id)
        )
        assert stale.scalar_one_or_none() is None
        saved = (await session.scalars(select(ConversationRunAttempt))).one()
        assert (saved.id, saved.attempt_no, saved.revision) == (attempt.id, 2, 3)
        assert (saved.status, saved.lease_token, saved.lease_expires_at) == ("running", new_token, _START + 5 * _MINUTE)
        assert saved.started_at == _START and saved.finished_at is None
        assert saved.resume_checkpoint_id == "root:before-restart"


async def test_retry_and_recovery_append_new_attempts_and_keep_failure_history(database: Database) -> None:
    run = await _create_run(database)
    first = _running_attempt(run.id)
    async with database.transaction() as session:
        session.add(first)
        await session.flush()
        first.status = "failed"
        first.finished_at = _START + _MINUTE
        first.lease_token = first.lease_expires_at = None
        first.error_code, first.error_message = "model.timeout", "模型响应超时"
        first.retry_at = _START + 2 * _MINUTE
        await session.execute(
            update(ConversationRun)
            .where(ConversationRun.id == run.id)
            .values(
                status="waiting",
                wait_reason="retry_backoff",
            )
        )

    retry = _running_attempt(run.id, number=2, reason="retry", started_at=_START + 2 * _MINUTE)
    async with database.transaction() as session:
        saved = await session.get(ConversationRun, run.id)
        assert saved is not None and (saved.status, saved.wait_reason) == ("waiting", "retry_backoff")
        assert (await session.scalars(select(ConversationRunAttempt.status))).all() == ["failed"]
        saved.status, saved.wait_reason = "running", None
        session.add(retry)

    restart = _START + 4 * _MINUTE
    recovery = _running_attempt(run.id, number=3, reason="recovery", checkpoint="root:42", started_at=restart)
    async with database.transaction() as session:
        expired = await session.get(ConversationRunAttempt, retry.id)
        assert expired is not None and expired.lease_expires_at is not None and expired.lease_expires_at < restart
        expired.status = "interrupted"
        expired.lease_token = expired.lease_expires_at = None
        expired.error_code, expired.error_message = "worker.lost", "执行进程中断"
        expired.finished_at = expired.retry_at = restart
        # 先释放活动尝试的唯一索引名额，再在同一事务内插入恢复记录。
        await session.flush()
        session.add(recovery)

    async with database.transaction() as session:
        history = (
            await session.scalars(select(ConversationRunAttempt).order_by(ConversationRunAttempt.attempt_no))
        ).all()
        assert [(a.attempt_no, a.start_reason, a.status, a.resume_checkpoint_id) for a in history] == [
            (1, "initial", "failed", None),
            (2, "retry", "interrupted", None),
            (3, "recovery", "running", "root:42"),
        ]
        assert history[0].retry_at == history[1].started_at == _START + 2 * _MINUTE
        assert history[1].finished_at == history[1].retry_at == history[2].started_at == restart
        assert [a.error_code for a in history] == ["model.timeout", "worker.lost", None]
        active = await session.get(ConversationRun, run.id)
        assert active is not None and active.status == "running" and active.started_at == _START
        assert active.error_code is None and active.result_data is None


@pytest.mark.parametrize("status", ["running", "waiting", "cancelling"])
async def test_only_one_active_attempt_per_run(database: Database, status: AttemptStatus) -> None:
    run = await _create_run(database)
    existing = _running_attempt(run.id)
    existing.status = status
    if status == "waiting":
        existing.lease_token = existing.lease_expires_at = None
    async with database.transaction() as session:
        session.add(existing)

    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(_running_attempt(run.id, number=2, reason="retry"))

    async with database.transaction() as session:
        assert (await session.scalars(select(ConversationRunAttempt.id))).all() == [existing.id]


async def test_attempt_numbers_are_scoped_to_run_and_survive_termination(database: Database) -> None:
    first, second = await _create_run(database), await _create_run(database)
    completed, cancelled = _running_attempt(first.id), _running_attempt(second.id)
    completed.status, cancelled.status = "completed", "cancelled"
    for attempt in (completed, cancelled):
        attempt.finished_at = attempt.started_at
        attempt.lease_token = attempt.lease_expires_at = None
    async with database.transaction() as session:
        session.add_all([completed, cancelled])

    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(_running_attempt(first.id))
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(_running_attempt(uuid7()))
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await session.execute(delete(ConversationRun).where(ConversationRun.id == first.id))


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"attempt_no": 0}, None),
        ({"attempt_no": -1}, None),
        ({"attempt_no": None}, None),
        ({"start_reason": "retry"}, "start_reason_valid"),
        ({"start_reason": "recovery"}, "start_reason_valid"),
        ({"attempt_no": 2}, "start_reason_valid"),
        ({"attempt_no": 2, "start_reason": "resume"}, "start_reason_valid"),
        ({"resume_checkpoint_id": "root:1"}, "start_reason_valid"),
        ({"attempt_no": 2, "start_reason": "retry", "resume_checkpoint_id": ""}, "checkpoint_valid"),
        ({"attempt_no": 2, "start_reason": "recovery", "resume_checkpoint_id": "   "}, "checkpoint_valid"),
        ({"status": "queued"}, None),
        ({"status": "running"}, "lease_valid"),
        ({"status": "running", "lease_token": UUID(int=1)}, "lease_valid"),
        ({"status": "cancelling", "lease_expires_at": _START + _MINUTE}, "lease_valid"),
        ({"status": "running", "lease_token": UUID(int=1), "lease_expires_at": _START}, "lease_valid"),
        ({"lease_token": UUID(int=1)}, "lease_valid"),
        ({"lease_expires_at": _START + _MINUTE}, "lease_valid"),
        ({"status": "cancelled", "finished_at": _START, "lease_token": UUID(int=1)}, "lease_valid"),
        ({"status": "failed", "finished_at": _START}, "error_valid"),
        ({"status": "interrupted", "finished_at": _START, "error_code": "worker.lost"}, "error_valid"),
        ({"status": "failed", "finished_at": _START, **_FAILURE, "error_code": " "}, "error_valid"),
        ({"status": "interrupted", "finished_at": _START, **_FAILURE, "error_message": ""}, "error_valid"),
        ({"error_message": "未结束"}, "error_valid"),
        ({"status": "completed", "finished_at": _START, **_FAILURE}, "error_valid"),
        ({"retry_at": _START}, "retry_valid"),
        ({"status": "cancelled", "finished_at": _START, "retry_at": _START}, "retry_valid"),
        ({"status": "failed", "finished_at": _START + _MINUTE, "retry_at": _START, **_FAILURE}, "retry_valid"),
        ({"started_at": None}, None),
        ({"finished_at": _START}, "lifecycle_valid"),
        ({"status": "completed"}, "lifecycle_valid"),
        ({"status": "interrupted", **_FAILURE}, "lifecycle_valid"),
        ({"status": "cancelled", "finished_at": _START - _MINUTE}, "lifecycle_valid"),
        ({"revision": 0}, "revision_valid"),
    ],
)
async def test_database_rejects_invalid_attempt_fields(
    database: Database, changes: dict[str, object], constraint: str | None
) -> None:
    run = await _create_run(database)
    values = {
        "id": uuid7(),
        "run_id": run.id,
        "attempt_no": 1,
        "start_reason": "initial",
        "status": "waiting",
        "started_at": _START,
        "created_at": _START,
        "updated_at": _START,
        **changes,
    }
    with pytest.raises(DatabaseConstraintError) as failure:
        async with database.transaction() as session:
            await session.execute(insert(ConversationRunAttempt).values(values))
    if constraint is not None:
        assert f"ck_conversation_run_attempts_{constraint}" in str(failure.value.driver_exception)


async def test_concurrent_attempts_on_a_migrated_run_have_one_winner(startup_settings: DatabaseSettings) -> None:
    async with open_database(startup_settings) as first, open_database(startup_settings) as second:
        await ensure_database_schema(first, metadata=load_model_metadata())
        run = await _create_run(first)
        ready = asyncio.Barrier(2)

        async def claim(database: Database, attempt: ConversationRunAttempt) -> UUID | None:
            try:
                async with database.transaction() as session:
                    await session.connection()
                    await ready.wait()
                    session.add(attempt)
            except DatabaseConstraintError as error:
                detail = str(error.driver_exception)
                assert "uq_conversation_run_attempts_active_run" in detail or (
                    "UNIQUE constraint failed: conversation_run_attempts.run_id" in detail
                )
                return None
            return attempt.id

        # 刻意使用不同编号，排除 (run_id, attempt_no) 唯一约束造成的假阳性。
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            left = group.create_task(claim(first, _running_attempt(run.id)))
            right = group.create_task(claim(second, _running_attempt(run.id, number=2, reason="recovery")))

        async with first.transaction() as session:
            winner = (await session.scalars(select(ConversationRunAttempt))).one()
            assert winner.run_id == run.id and winner.status == "running"
            assert {left.result(), right.result()} == {winner.id, None}
