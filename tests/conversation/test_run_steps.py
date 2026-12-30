"""验证执行步骤的状态组合、审批和输入、父子与重试归属、编号分配及事务回滚。"""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid7

import pytest
from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.bootstrap.model_registry import load_model_metadata
from app.config.database import DatabaseSettings
from app.conversation.persistence.models import ConversationRun, ConversationRunAttempt, ConversationRunStep
from app.storage.database import Database, open_database
from app.storage.errors import DatabaseConstraintError
from app.storage.migration import ensure_database_schema
from tests.conversation.factories import create_conversation, make_attempt, make_run, make_step

pytestmark = pytest.mark.asyncio

_START = datetime(2026, 12, 30, 12, tzinfo=UTC)
_END = _START + timedelta(seconds=2)
_RESULT: dict[str, object] = {"version": 1, "finish_reason": "stop"}
_USAGE: dict[str, object] = {
    "version": 1,
    "source": "measured",
    "input_tokens": 8,
    "output_tokens": 4,
    "total_tokens": 12,
}
_ERROR = {"error_code": "model.timeout", "error_message": "模型响应超时"}


async def _start(database: Database) -> ConversationRunAttempt:
    thread = await create_conversation(database)
    run = make_run(thread)
    run.status = "running"
    run.started_at = _START
    attempt = make_attempt(run.id, started_at=_START)
    async with database.transaction() as session:
        session.add(run)
        await session.flush()
        session.add(attempt)
    return attempt


async def _allocate_number(session: AsyncSession, run_id: UUID) -> int:
    # 直接验证同一事务内原子分配编号和写入步骤的数据库行为。
    result = await session.execute(
        update(ConversationRun)
        .where(ConversationRun.id == run_id)
        .values(last_step_no=ConversationRun.last_step_no + 1, revision=ConversationRun.revision + 1)
        .returning(ConversationRun.last_step_no)
    )
    return result.scalar_one()


async def test_rejected_approval_completes_while_tool_is_skipped_without_starting(database: Database) -> None:
    attempt = await _start(database)
    async with database.transaction() as session:
        model = make_step(attempt, await _allocate_number(session, attempt.run_id))
        model.status = "completed"
        model.finished_at = _START
        model.result_data = {
            "version": 1,
            "finish_reason": "tool_calls",
            "tool_calls": [{"id": "call_write", "name": "write_file", "arguments": {"path": "review.md"}}],
        }
        model.usage_data = _USAGE
        session.add(model)
        await session.flush()
        tool = make_step(
            attempt,
            await _allocate_number(session, attempt.run_id),
            kind="tool_call",
            name="write_file",
            parent_id=model.id,
        )
        tool.status, tool.started_at = "pending", None
        tool.tool_call_id = "call_write"
        tool.input_data = {"version": 1, "arguments": {"path": "review.md"}, "approval_required": True}
        session.add(tool)
        await session.flush()
        approval = make_step(
            attempt,
            await _allocate_number(session, attempt.run_id),
            kind="approval",
            name="tool_execution",
            parent_id=tool.id,
        )
        approval.status = "waiting"
        session.add(approval)
        await session.execute(
            update(ConversationRunAttempt)
            .where(ConversationRunAttempt.id == attempt.id)
            .values(status="waiting", lease_token=None, lease_expires_at=None)
        )
        await session.execute(
            update(ConversationRun)
            .where(ConversationRun.id == attempt.run_id)
            .values(status="waiting", wait_reason="approval")
        )

    async with database.transaction() as session:
        request = await session.get(ConversationRunStep, approval.id)
        assert request is not None and request.revision == 1 and request.status == "waiting"
        assert request.parent_step_id == tool.id and request.result_data is None
        request.status, request.finished_at = "completed", _END
        request.result_data = {"version": 1, "decision": "reject"}
        request.revision += 1
        pending = await session.get(ConversationRunStep, tool.id)
        assert pending is not None and pending.status == "pending"
        pending.status, pending.finished_at = "skipped", _END
        pending.result_data = {"version": 1, "reason": "approval_rejected"}

    async with database.transaction() as session:
        # 旧页面再次提交相反的审批决定时，版本条件应阻止覆盖。
        stale = await session.execute(
            update(ConversationRunStep)
            .where(ConversationRunStep.id == approval.id, ConversationRunStep.revision == 1)
            .values(result_data={"version": 1, "decision": "approve_once"})
            .returning(ConversationRunStep.id)
        )
        assert stale.scalar_one_or_none() is None
        rows = (await session.scalars(select(ConversationRunStep).order_by(ConversationRunStep.step_no))).all()
        assert [(row.kind, row.status) for row in rows] == [
            ("model_call", "completed"),
            ("tool_call", "skipped"),
            ("approval", "completed"),
        ]
        assert rows[0].usage_data == _USAGE and rows[0].result_data == model.result_data
        assert rows[1].parent_step_id == model.id and rows[1].tool_call_id == "call_write"
        assert rows[1].started_at is None and rows[1].finished_at == _END
        assert rows[1].input_data == tool.input_data and rows[1].result_data == {
            "version": 1,
            "reason": "approval_rejected",
        }
        assert rows[2].revision == 2 and rows[2].result_data == {"version": 1, "decision": "reject"}


async def test_retry_across_attempts_keeps_operation_and_original_usage(database: Database) -> None:
    first = await _start(database)
    second = make_attempt(first.run_id, number=2, reason="recovery", checkpoint="root:42", started_at=_END)
    async with database.transaction() as session:
        step = make_step(first, await _allocate_number(session, first.run_id))
        step.status, step.finished_at = "interrupted", _END
        step.error_code, step.error_message = "worker.lost", "执行进程中断"
        step.usage_data = _USAGE
        session.add(step)
        await session.execute(
            update(ConversationRunAttempt)
            .where(ConversationRunAttempt.id == first.id)
            .values(
                status="interrupted",
                error_code=step.error_code,
                error_message=step.error_message,
                lease_token=None,
                lease_expires_at=None,
                finished_at=_END,
            )
        )
        session.add(second)
        await session.flush()
        retry = make_step(second, await _allocate_number(session, second.run_id), retry_of=step)
        retry.status, retry.finished_at = "failed", _END
        retry.error_code, retry.error_message = "model.timeout", "模型响应超时"
        session.add(retry)
        await session.flush()
        final = make_step(second, await _allocate_number(session, second.run_id), retry_of=retry)
        final.status, final.finished_at = "completed", _END
        final.result_data = _RESULT
        session.add(final)

    async with database.transaction() as session:
        rows = (await session.scalars(select(ConversationRunStep).order_by(ConversationRunStep.step_no))).all()
        assert [(r.step_no, r.attempt_id, r.status, r.retry_of_step_id) for r in rows] == [
            (1, first.id, "interrupted", None),
            (2, second.id, "failed", step.id),
            (3, second.id, "completed", retry.id),
        ]
        assert {r.operation_id for r in rows} == {step.id}
        assert rows[0].usage_data == _USAGE and rows[1].error_code == "model.timeout"
        assert rows[2].result_data == _RESULT and rows[2].usage_data is None
        assert (await session.scalars(select(ConversationRun.last_step_no))).one() == 3

    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await session.execute(delete(ConversationRunStep).where(ConversationRunStep.id == retry.id))


async def test_parallel_calls_can_finish_out_of_order_before_user_input(database: Database) -> None:
    attempt = await _start(database)
    async with database.transaction() as session:
        model = make_step(attempt, await _allocate_number(session, attempt.run_id))
        model.status, model.finished_at = "completed", _START
        model.result_data = {"version": 1, "finish_reason": "tool_calls"}
        session.add(model)
        await session.flush()
        for name, kind in (("read_file", "tool_call"), ("search_files", "tool_call"), ("ask_user", "user_input")):
            step = make_step(
                attempt, await _allocate_number(session, attempt.run_id), kind=kind, name=name, parent_id=model.id
            )
            step.tool_call_id = f"call_{name}"
            if kind == "user_input":
                step.status = "waiting"
                step.input_data = {"version": 1, "questions": [{"id": "format", "type": "text"}]}
            session.add(step)

    async with database.transaction() as session:
        calls = select(ConversationRunStep).where(ConversationRunStep.parent_step_id == model.id)
        read, search, question = (await session.scalars(calls.order_by(ConversationRunStep.step_no))).all()
        assert [row.status for row in (read, search, question)] == ["running", "running", "waiting"]
        search.status, search.finished_at = "completed", _START
        search.result_data = {"version": 1, "output": {"matches": []}}
        read.status, read.finished_at = "cancelled", _END
        question.status, question.finished_at = "completed", _END
        question.result_data = {"version": 1, "answers": {"format": "Markdown"}}

    async with database.transaction() as session:
        rows = (await session.scalars(calls.order_by(ConversationRunStep.step_no))).all()
        assert [(row.step_no, row.status) for row in rows] == [(2, "cancelled"), (3, "completed"), (4, "completed")]
        assert rows[2].result_data == {"version": 1, "answers": {"format": "Markdown"}}
        assert rows[2].tool_call_id == "call_ask_user"


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"step_no": 0}, "step_no_valid"),
        ({"step_no": -1}, "step_no_valid"),
        ({"step_no": None}, None),
        ({"name": " "}, "name_not_blank"),
        ({"kind": "agent_task"}, "kind_valid"),
        ({"status": "queued"}, None),
        ({"status": "cancelling"}, None),
        ({"status": "waiting"}, "waiting_valid"),
        ({"kind": "tool_call", "status": "waiting"}, "waiting_valid"),
        ({"kind": "approval"}, "approval_parent_valid"),
        ({"parent_step_id": UUID(int=1)}, "parent_step_valid"),
        ({"retry_of_step_id": UUID(int=1)}, "operation_valid"),
        ({"operation_id": UUID(int=2)}, "operation_valid"),
        ({"operation_id": None}, None),
        ({"tool_call_id": "call_x"}, "tool_call_valid"),
        ({"kind": "tool_call", "tool_call_id": "call_x"}, "tool_call_valid"),
        ({"kind": "tool_call", "parent_step_id": UUID(int=2), "tool_call_id": " "}, "tool_call_valid"),
        ({"input_data": None}, None),
        ({"result_data": _RESULT}, "result_valid"),
        ({"status": "completed", "finished_at": _END}, "result_valid"),
        ({"status": "skipped", "finished_at": _END}, "result_valid"),
        ({"kind": "tool_call", "usage_data": _USAGE}, "usage_valid"),
        ({"status": "pending", "started_at": None, "usage_data": _USAGE}, "usage_valid"),
        ({"error_code": "model.timeout"}, "error_valid"),
        ({"status": "failed", "finished_at": _END}, "error_valid"),
        ({"status": "failed", "finished_at": _END, **_ERROR, "error_code": ""}, "error_valid"),
        ({"status": "interrupted", "finished_at": _END, **_ERROR, "error_message": " "}, "error_valid"),
        ({"status": "pending"}, "lifecycle_valid"),
        ({"started_at": None}, "lifecycle_valid"),
        ({"finished_at": _END}, "lifecycle_valid"),
        ({"status": "completed", "result_data": _RESULT}, "lifecycle_valid"),
        ({"status": "cancelled"}, "lifecycle_valid"),
        ({"status": "interrupted", "started_at": None, "finished_at": _END, **_ERROR}, "lifecycle_valid"),
        ({"status": "failed", "finished_at": _START - timedelta(seconds=1), **_ERROR}, "time_order_valid"),
        ({"revision": 0}, "revision_valid"),
    ],
)
async def test_invalid_step_is_rejected(database: Database, changes: dict[str, object], constraint: str | None) -> None:
    attempt = await _start(database)
    values = {
        "id": UUID(int=1),
        "run_id": attempt.run_id,
        "attempt_id": attempt.id,
        "step_no": 1,
        "operation_id": UUID(int=1),
        "kind": "model_call",
        "name": "chat_completion",
        "status": "running",
        "started_at": _START,
        "created_at": _START,
        "updated_at": _START,
        "input_data": {"version": 1},
        **changes,
    }
    with pytest.raises(DatabaseConstraintError) as failure:
        async with database.transaction() as session:
            await session.execute(insert(ConversationRunStep).values(values))
    if constraint:
        assert f"ck_conversation_run_steps_{constraint}" in str(failure.value.driver_exception)


async def test_step_foreign_keys_and_numbers_cannot_cross_run_or_operation(database: Database) -> None:
    first, other = await _start(database), await _start(database)
    async with database.transaction() as session:
        original = make_step(first, await _allocate_number(session, first.run_id))
        original.status, original.finished_at = "failed", _END
        original.error_code, original.error_message = "model.timeout", "请求超时"
        foreign = make_step(other, await _allocate_number(session, other.run_id))
        session.add_all([original, foreign])

    wrong_attempt = make_step(first, 2)
    wrong_attempt.attempt_id = other.id
    wrong_operation = make_step(first, 2, retry_of=original)
    wrong_operation.operation_id = uuid7()
    for invalid in (
        wrong_attempt,
        wrong_operation,
        make_step(first, 2, parent_id=foreign.id),
        make_step(first, 2, retry_of=foreign),
        make_step(first, 1),
    ):
        with pytest.raises(DatabaseConstraintError):
            async with database.transaction() as session:
                assert await _allocate_number(session, first.run_id) == 2
                session.add(invalid)

    async with database.transaction() as session:
        assert (await session.scalars(select(ConversationRun.last_step_no))).all() == [1, 1]
        assert set(await session.scalars(select(ConversationRunStep.id))) == {original.id, foreign.id}
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await session.execute(delete(ConversationRunAttempt).where(ConversationRunAttempt.id == first.id))


async def test_two_connections_allocate_distinct_numbers_on_a_migrated_run(startup_settings: DatabaseSettings) -> None:
    async with open_database(startup_settings) as first, open_database(startup_settings) as second:
        await ensure_database_schema(first, metadata=load_model_metadata())
        attempt = await _start(first)
        ready = asyncio.Barrier(2)

        async def append(database: Database) -> int:
            async with database.transaction() as session:
                await session.connection()
                await ready.wait()
                number = await _allocate_number(session, attempt.run_id)
                session.add(make_step(attempt, number, kind="tool_call", name="read_file"))
            return number

        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            left = group.create_task(append(first))
            right = group.create_task(append(second))
        assert {left.result(), right.result()} == {1, 2}
        async with first.transaction() as session:
            run = await session.get(ConversationRun, attempt.run_id)
            assert run is not None and (run.last_step_no, run.revision) == (2, 3)
            numbers = select(ConversationRunStep.step_no).order_by(ConversationRunStep.step_no)
            assert (await session.scalars(numbers)).all() == [1, 2]
