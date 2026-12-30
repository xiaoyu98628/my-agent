"""验证执行任务的状态组合、快照、调度互斥、父子归属和历史条目外键。"""

import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid7

import pytest
from sqlalchemy import delete, insert, select, update

from app.bootstrap.model_registry import load_model_metadata
from app.config.database import DatabaseSettings
from app.conversation.persistence.models import (
    ConversationEntry,
    ConversationRun,
    ConversationRunStep,
    ConversationThread,
)
from app.conversation.run_data import (
    AgentTaskRunData,
    ChatRunData,
    CompactionRunData,
    RunWaitReason,
    dump_run_data,
    validate_run_data,
)
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseConstraintError
from app.storage.migration import ensure_database_schema
from tests.conversation.factories import (
    agent_snapshot,
    create_conversation,
    make_attempt,
    make_entry,
    make_run,
    make_step,
    make_thread,
    model_ref,
    run_model_snapshot,
    run_payload,
)

pytestmark = pytest.mark.asyncio

_TIME = datetime(2026, 12, 30, 9, 30, tzinfo=UTC)
_RESULT: dict[str, object] = {"version": 1, "entry_sequence": 2}
_MESSAGE = {"version": 1, "blocks": [{"type": "text", "text": "检查数据库迁移。"}]}


async def test_queued_run_keeps_snapshots_after_thread_configuration_changes(database: Database) -> None:
    main = await create_conversation(database)
    run = make_run(main)
    run.model_snapshot["parameters"] = {"version": 1, "temperature": 0.2, "top_p": None}
    run.agent_snapshot = agent_snapshot("reviewer")
    async with database.transaction() as session:
        session.add(run)
        await session.flush()
        session.add(make_entry(main.id, 1, "user_message", _MESSAGE, run_id=run.id))
        await session.execute(
            update(ConversationThread)
            .where(ConversationThread.id == main.id)
            .values(last_sequence=1, model_snapshot=model_ref("模型 B"), agent_snapshot=agent_snapshot("other"))
        )

    async with database.transaction() as session:
        saved = await session.get(ConversationRun, run.id)
        assert saved is not None
        assert (saved.kind, saved.status, saved.revision) == ("chat", "queued", 1)
        assert saved.last_step_no == 0
        assert saved.request_id == run.request_id
        assert saved.parent_run_id is saved.parent_step_id is saved.wait_reason is None
        assert saved.started_at is saved.cancel_requested_at is saved.finished_at is None
        assert saved.error_code is saved.error_message is saved.result_data is None
        assert saved.model_snapshot == run.model_snapshot
        assert saved.agent_snapshot == run.agent_snapshot
        data = validate_run_data(run_payload(saved))
        assert isinstance(data, ChatRunData)
        assert data.model_snapshot.display_name == "模型 A"
        assert data.agent_snapshot.role_key == "reviewer"
        assert data.model_snapshot.parameters is not None
        assert data.model_snapshot.parameters.model_fields_set == {"version", "temperature", "top_p"}
        assert dump_run_data(data)["model_snapshot"] == run.model_snapshot
        entry = (await session.scalars(select(ConversationEntry))).one()
        assert (entry.thread_id, entry.run_id) == (saved.thread_id, saved.id)
        assert saved.input_data == {"version": 1, "entry_sequence": entry.sequence}


async def test_request_id_is_unique_across_threads_and_rolls_back_the_whole_batch(database: Database) -> None:
    main = await create_conversation(database)
    other = await create_conversation(database)
    first, duplicate = make_run(main), make_run(other)
    duplicate.request_id = first.request_id
    async with database.transaction() as session:
        session.add(first)
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(make_run(other))
            await session.flush()
            session.add(duplicate)
    async with database.transaction() as session:
        assert (await session.scalars(select(ConversationRun.id))).all() == [first.id]


@pytest.mark.parametrize("reason", ["approval", "user_input", "child_runs", "retry_backoff"])
async def test_wait_and_resume_keep_the_same_run_and_start_time(database: Database, reason: RunWaitReason) -> None:
    main = await create_conversation(database)
    run = make_run(main)
    started = datetime.now(UTC)
    run.status = "running"
    run.started_at = started
    async with database.transaction() as session:
        session.add(run)
        await session.flush()
        session.add(make_entry(main.id, 1, "user_message", _MESSAGE, run_id=run.id))
        run.status = "waiting"
        run.wait_reason = reason

    async with database.transaction() as session:
        waiting = await session.get(ConversationRun, run.id)
        assert waiting is not None and (waiting.status, waiting.wait_reason) == ("waiting", reason)
        waiting.status = "running"
        waiting.wait_reason = None
        await session.flush()
        answer = {"version": 1, "blocks": [{"type": "text", "text": "已检查。"}]}
        session.add(make_entry(main.id, 2, "assistant_message", answer, run_id=run.id))
        waiting.status = "completed"
        waiting.result_data = _RESULT
        waiting.finished_at = datetime.now(UTC)

    async with database.transaction() as session:
        saved = await session.get(ConversationRun, run.id)
        assert saved is not None and saved.status == "completed"
        assert saved.wait_reason is None and saved.started_at == started and saved.finished_at is not None
        reply = (
            await session.scalars(select(ConversationEntry).where(ConversationEntry.kind == "assistant_message"))
        ).one()
        assert reply.run_id == saved.id
        assert saved.result_data == {"version": 1, "entry_sequence": reply.sequence}
        data = validate_run_data(run_payload(saved))
        assert isinstance(data, ChatRunData) and data.result_data is not None
        assert (data.input_data.entry_sequence, data.result_data.entry_sequence) == (1, reply.sequence)


async def test_pending_cancellation_and_preflight_failure_do_not_require_a_start_time(database: Database) -> None:
    main = await create_conversation(database)
    cancelled, failed = make_run(main), make_run(main, sequence=2)
    cancelled.status = "cancelled"
    cancelled.cancel_requested_at = cancelled.finished_at = datetime.now(UTC)
    failed.status = "failed"
    failed.error_code = "run.model_unavailable"
    failed.error_message = "模型已停用"
    failed.finished_at = datetime.now(UTC)
    async with database.transaction() as session:
        session.add_all([cancelled, failed])
    async with database.transaction() as session:
        rows = {row.id: row for row in await session.scalars(select(ConversationRun))}
        assert rows[cancelled.id].status == "cancelled"
        assert rows[failed.id].status == "failed"
        assert rows[failed.id].error_code == failed.error_code
        assert all(row.started_at is None and row.result_data is None for row in rows.values())


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"kind": "automatic_compaction"}, "kind_valid"),
        ({"status": "unknown"}, None),
        ({"kind": "agent_task", "parent_run_id": UUID(int=2)}, "parent_valid"),
        ({"kind": "agent_task", "parent_step_id": UUID(int=3)}, "parent_valid"),
        ({"kind": "agent_task", "parent_run_id": UUID(int=1), "parent_step_id": UUID(int=3)}, "parent_valid"),
        ({"parent_step_id": UUID(int=3)}, "parent_valid"),
        ({"kind": "context_compaction", "parent_run_id": UUID(int=2)}, "parent_valid"),
        ({"status": "waiting", "started_at": _TIME}, "wait_reason_valid"),
        ({"status": "waiting", "started_at": _TIME, "wait_reason": "invalid"}, "wait_reason_valid"),
        ({"status": "running", "started_at": _TIME, "wait_reason": "approval"}, "wait_reason_valid"),
        ({"status": "running"}, "lifecycle_valid"),
        ({"status": "running", "started_at": _TIME, "finished_at": _TIME}, "lifecycle_valid"),
        ({"status": "cancelling", "started_at": _TIME}, "lifecycle_valid"),
        ({"status": "cancelled", "finished_at": _TIME}, "lifecycle_valid"),
        ({"status": "cancelled", "cancel_requested_at": _TIME}, "lifecycle_valid"),
        ({"status": "completed", "started_at": _TIME, "result_data": _RESULT}, "lifecycle_valid"),
        ({"status": "completed", "started_at": _TIME, "finished_at": _TIME}, "result_valid"),
        ({"status": "failed", "finished_at": _TIME}, "error_valid"),
        ({"status": "failed", "finished_at": _TIME, "error_code": " ", "error_message": "失败"}, "error_valid"),
        ({"status": "failed", "finished_at": _TIME, "error_code": "run.failed", "error_message": " "}, "error_valid"),
        ({"error_message": "未执行"}, "error_valid"),
        ({"started_at": _TIME}, "lifecycle_valid"),
        ({"result_data": _RESULT}, "result_valid"),
        ({"input_data": None}, None),
        ({"model_snapshot": None}, None),
        ({"agent_snapshot": None}, None),
        ({"revision": 0}, "revision_valid"),
        ({"last_step_no": -1}, "last_step_no_valid"),
        ({"last_step_no": None}, None),
    ],
)
async def test_database_rejects_invalid_run_fields(
    database: Database, changes: dict[str, object], constraint: str | None
) -> None:
    main = await create_conversation(database)
    values = {
        "id": UUID(int=1),
        "conversation_id": main.conversation_id,
        "thread_id": main.id,
        "kind": "chat",
        "request_id": uuid7(),
        "input_data": {"version": 1, "entry_sequence": 1},
        "model_snapshot": run_model_snapshot(main.model_snapshot),
        "agent_snapshot": main.agent_snapshot,
        "created_at": _TIME,
        "updated_at": _TIME,
        **changes,
    }
    with pytest.raises(DatabaseConstraintError) as failure:
        async with database.transaction() as session:
            await session.execute(insert(ConversationRun).values(values))
    if constraint is not None:
        assert f"ck_conversation_runs_{constraint}" in str(failure.value.driver_exception)


async def test_children_share_a_delegating_step_while_parent_waits(database: Database) -> None:
    main = await create_conversation(database)
    parent = make_run(main)
    parent.started_at = datetime.now(UTC)
    parent.status = "waiting"
    parent.wait_reason = "child_runs"
    parent.last_step_no = 1
    attempt = make_attempt(parent.id, started_at=parent.started_at)
    attempt.status = "waiting"
    attempt.lease_token = attempt.lease_expires_at = None
    dispatch = make_step(attempt, 1, kind="agent_dispatch", name="delegate_tasks")
    dispatch.status = "waiting"
    children = [make_thread(main.conversation_id, kind="subagent", parent_id=main.id) for _ in range(2)]
    async with database.transaction() as session:
        session.add_all([parent, *children])
        await session.flush()
        session.add(attempt)
        await session.flush()
        session.add(dispatch)
        await session.flush()
        for child in children:
            run = make_run(child, kind="agent_task", parent_run_id=parent.id, parent_step_id=dispatch.id)
            run.status = "running"
            run.started_at = datetime.now(UTC)
            session.add(run)

    async with database.transaction() as session:
        delegated = (
            select(ConversationRun)
            .join(ConversationRunStep, ConversationRun.parent_step_id == ConversationRunStep.id)
            .where(
                ConversationRunStep.id == dispatch.id,
                ConversationRunStep.run_id == parent.id,
                ConversationRunStep.kind == "agent_dispatch",
                ConversationRunStep.status == "waiting",
            )
        )
        rows = (await session.scalars(delegated)).all()
        assert {row.thread_id for row in rows} == {child.id for child in children}
        assert all(row.parent_run_id == parent.id and row.status == "running" for row in rows)
        for row in rows:
            data = validate_run_data(run_payload(row))
            assert isinstance(data, AgentTaskRunData) and data.result_data is None
            assert data.agent_snapshot.role_key == "reviewer"
    # 暂时移除步骤与尝试，单独验证子任务外键仍然阻止删除父任务。失败后事务整体回滚。
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await session.delete(dispatch)
            await session.flush()
            await session.delete(attempt)
            await session.flush()
            await session.delete(parent)


async def test_thread_and_parent_run_must_belong_to_the_same_conversation(database: Database) -> None:
    first, second = await create_conversation(database), await create_conversation(database)
    parent = make_run(first)
    child = make_thread(second.conversation_id, kind="subagent", parent_id=second.id)
    async with database.transaction() as session:
        session.add_all([parent, child])
    wrong_thread = make_run(second)
    wrong_thread.conversation_id = first.conversation_id
    wrong_parent = make_run(child, kind="agent_task", parent_run_id=parent.id, parent_step_id=uuid7())
    for invalid in (wrong_thread, wrong_parent):
        with pytest.raises(DatabaseConstraintError):
            async with database.transaction() as session:
                session.add(invalid)


async def test_entry_requires_existing_run_in_its_own_thread(database: Database) -> None:
    main = await create_conversation(database)
    other = make_thread(main.conversation_id, kind="temporary", parent_id=main.id)
    run = make_run(main)
    async with database.transaction() as session:
        session.add_all([run, other])
    # 先试跨线程写入，避免 (run_id, kind) 唯一约束先于联合外键拒绝插入。
    for thread_id, run_id in ((other.id, run.id), (main.id, uuid7())):
        with pytest.raises(DatabaseConstraintError):
            async with database.transaction() as session:
                session.add(make_entry(thread_id, 1, "user_message", _MESSAGE, run_id=run_id))

    async with database.transaction() as session:
        session.add(make_entry(main.id, 1, "user_message", _MESSAGE, run_id=run.id))
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await session.execute(delete(ConversationRun).where(ConversationRun.id == run.id))


async def test_active_run_blocks_queued_compaction_until_cancellation_finishes(database: Database) -> None:
    main = await create_conversation(database)
    active, queued = make_run(main), make_run(main, kind="context_compaction")
    async with database.transaction() as session:
        session.add_all([active, queued])

    start = update(ConversationRun).where(ConversationRun.id == queued.id)
    for status in ("running", "waiting", "cancelling"):
        async with database.transaction() as session:
            row = await session.get(ConversationRun, active.id)
            assert row is not None
            row.status = status
            row.started_at = row.started_at or datetime.now(UTC)
            row.wait_reason = "approval" if status == "waiting" else None
            if status == "cancelling":
                row.cancel_requested_at = datetime.now(UTC)
        with pytest.raises(DatabaseConstraintError):
            async with database.transaction() as session:
                await session.execute(start.values(status="running", started_at=datetime.now(UTC)))

    async with database.transaction() as session:
        await session.execute(
            update(ConversationRun)
            .where(ConversationRun.id == active.id)
            .values(status="cancelled", finished_at=datetime.now(UTC))
        )
        await session.execute(start.values(status="running", started_at=datetime.now(UTC)))
    async with database.transaction() as session:
        saved = await session.get(ConversationRun, queued.id)
        assert saved is not None and saved.status == "running"
        assert saved.input_data == {"version": 1, "history_through_sequence": 1}
        data = validate_run_data(run_payload(saved))
        assert isinstance(data, CompactionRunData) and data.result_data is None
        assert data.agent_snapshot.role_key == "context_compactor"


async def test_concurrent_claims_start_only_one_run_on_a_migrated_thread(startup_settings: DatabaseSettings) -> None:
    # 两个独立连接池使用同一隔离库，避免单连接池把竞争请求提前串行化。
    async with open_database(startup_settings) as first, open_database(startup_settings) as second:
        await ensure_database_schema(first, metadata=load_model_metadata())
        main = await create_conversation(first)
        chat, compaction = make_run(main), make_run(main, kind="context_compaction")
        async with first.transaction() as session:
            session.add_all([chat, compaction])

        ready = asyncio.Barrier(2)

        async def claim(database: Database, run_id: UUID) -> UUID | None:
            try:
                async with database.transaction() as session:
                    await session.connection()
                    await ready.wait()
                    result = await session.execute(
                        update(ConversationRun)
                        .where(ConversationRun.id == run_id, ConversationRun.status == "queued")
                        .values(status="running", started_at=datetime.now(UTC), revision=ConversationRun.revision + 1)
                        .returning(ConversationRun.id)
                    )
                    return result.scalar_one()
            except DatabaseConstraintError:
                return None

        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            left = group.create_task(claim(first, chat.id))
            right = group.create_task(claim(second, compaction.id))

        async with first.transaction() as session:
            rows = (await session.scalars(select(ConversationRun))).all()
            (winner,) = [row for row in rows if row.status == "running"]
            (pending,) = [row for row in rows if row.status == "queued"]
            assert {left.result(), right.result()} == {winner.id, None}
            assert winner.revision == 2 and winner.started_at is not None
            assert pending.revision == 1 and pending.started_at is None
            for row in rows:
                assert validate_run_data(run_payload(row)).status == row.status
