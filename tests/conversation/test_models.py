"""在隔离数据库中验证线程归属、历史顺序、执行关联、跨线程投递、上下文压缩和事务回滚。"""

from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid7

import pytest
from pydantic import BaseModel
from sqlalchemy import delete, insert, select, update

from app.conversation.entry_data import (
    ContextTokenUsage,
    QuoteBlock,
    UserMessageData,
    check_quote_source,
    dump_entry_data,
    validate_entry_data,
)
from app.conversation.persistence.models import (
    Conversation,
    ConversationContextCompaction,
    ConversationEntry,
    ConversationRun,
    ConversationRunStep,
    ConversationThread,
)
from app.conversation.run_data import (
    AgentTaskRunData,
    CompactedResult,
    CompactionRunData,
    SkippedResult,
    dump_run_data,
    validate_run_data,
)
from app.storage.database import Database
from app.storage.errors import DatabaseConstraintError
from tests.conversation.factories import (
    create_conversation,
    make_attempt,
    make_entry,
    make_run,
    make_step,
    make_thread,
    model_ref,
    run_payload,
)

pytestmark = pytest.mark.asyncio


async def test_new_conversation_defaults_and_independent_message_time(database: Database) -> None:
    main = await create_conversation(database)

    async with database.transaction() as session:
        saved = await session.get(Conversation, main.conversation_id)
        assert saved is not None
        assert (saved.title_source, saved.revision, saved.branch_title_number) == ("default", 1, None)
        assert saved.last_message_at is saved.workspace_id is None
        assert saved.pinned_at is saved.archived_at is saved.deleted_at is None
        thread = await session.get(ConversationThread, main.id)
        assert thread is not None
        assert (thread.kind, thread.revision, thread.last_sequence) == ("main", 1, 0)
        assert thread.model_snapshot == main.model_snapshot
        assert thread.agent_snapshot == main.agent_snapshot
        assert thread.title is thread.title_source is thread.parent_thread_id is thread.closed_at is None
        created_at = saved.created_at
        saved.last_message_at = created_at + timedelta(minutes=1)
        saved.updated_at = created_at + timedelta(minutes=2)
        saved.title_source = "manual"
        saved.title = "手动改名"

    async with database.transaction() as session:
        row = await session.get(Conversation, main.conversation_id)
        assert row is not None and row.title_source == "manual"
        assert row.created_at == created_at
        assert row.last_message_at == created_at + timedelta(minutes=1)
        assert row.updated_at == created_at + timedelta(minutes=2)


async def test_history_keeps_both_model_changes_without_a_following_run(database: Database) -> None:
    main = await create_conversation(database)
    run = make_run(main)
    first, second = main.model_snapshot, model_ref("模型 B")
    question = {"version": 1, "blocks": [{"type": "text", "text": "你好"}]}
    answer = {"version": 1, "blocks": [{"type": "text", "text": "你好，有什么可以帮忙的？"}]}
    forward = {"version": 1, "previous": first, "current": second}
    backward = {"version": 1, "previous": second, "current": first}
    async with database.transaction() as session:
        session.add(run)
        await session.flush()
        session.add_all(
            [
                make_entry(main.id, 1, "user_message", question, run_id=run.id),
                make_entry(main.id, 2, "assistant_message", answer, run_id=run.id),
                make_entry(main.id, 3, "model_changed", forward),
                make_entry(main.id, 4, "model_changed", backward),
            ]
        )

    history = select(ConversationEntry).where(ConversationEntry.thread_id == main.id)
    async with database.transaction() as session:
        rows = (await session.scalars(history.order_by(ConversationEntry.sequence))).all()
        assert [(row.sequence, row.kind, row.run_id, row.data) for row in rows] == [
            (1, "user_message", run.id, question),
            (2, "assistant_message", run.id, answer),
            (3, "model_changed", None, forward),
            (4, "model_changed", None, backward),
        ]


async def test_compaction_markers_can_repeat_without_occupying_message_run_ids(database: Database) -> None:
    main = await create_conversation(database)
    run = make_run(main)
    data = dump_entry_data("context_compacted", {"version": 1, "trigger": "automatic", "through_sequence": 1})
    question = {"version": 1, "blocks": [{"type": "text", "text": "确认会话标题。"}]}
    async with database.transaction() as session:
        session.add(run)
        await session.flush()
        session.add(make_entry(main.id, 1, "user_message", question, run_id=run.id))
        session.add(make_entry(main.id, 2, "context_compacted", data))
        session.add(make_entry(main.id, 3, "context_compacted", {**data, "trigger": "manual"}))

    history = select(ConversationEntry).where(ConversationEntry.kind == "context_compacted")
    async with database.transaction() as session:
        rows = (await session.scalars(history.order_by(ConversationEntry.sequence))).all()
        assert [(row.sequence, row.data["trigger"]) for row in rows] == [(2, "automatic"), (3, "manual")]
        assert all(row.run_id is None and row.source_run_id is None for row in rows)

    with pytest.raises(DatabaseConstraintError) as failure:
        async with database.transaction() as session:
            session.add(make_entry(main.id, 4, "context_compacted", data, run_id=run.id))
    assert "ck_conversation_entries_kind_run_valid" in str(failure.value.driver_exception)


@pytest.mark.parametrize("kind", ["user_message", "assistant_message"])
async def test_each_run_allows_only_one_message_of_each_kind(
    database: Database, kind: Literal["user_message", "assistant_message"]
) -> None:
    main = await create_conversation(database)
    run = make_run(main)
    data = {"version": 1, "blocks": [{"type": "text", "text": "消息"}]}
    async with database.transaction() as session:
        session.add(run)
        await session.flush()
        session.add(make_entry(main.id, 1, kind, data, run_id=run.id))
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(make_entry(main.id, 2, kind, data, run_id=run.id))


async def test_sequence_is_local_to_thread_and_duplicate_rolls_back_update(database: Database) -> None:
    first = await create_conversation(database)
    second = make_thread(first.conversation_id, kind="temporary", parent_id=first.id)
    other = await create_conversation(database)
    async with database.transaction() as session:
        session.add(second)

    message = {"version": 1, "blocks": [{"type": "text", "text": "第一条"}]}
    async with database.transaction() as session:
        runs = [make_run(row) for row in (first, second, other)]
        session.add_all(runs)
        await session.flush()
        for run in runs:
            session.add(make_entry(run.thread_id, 1, "user_message", message, run_id=run.id))
        await session.execute(update(ConversationThread).values(last_sequence=1))

    target = model_ref("模型 B")
    change = {"version": 1, "previous": first.model_snapshot, "current": target}
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await session.execute(
                update(ConversationThread)
                .where(ConversationThread.id == first.id)
                .values(model_snapshot=target, last_sequence=2)
            )
            session.add(make_entry(first.id, 1, "model_changed", change))

    async with database.transaction() as session:
        saved = await session.get(ConversationThread, first.id)
        assert saved is not None and saved.last_sequence == 1
        assert saved.model_snapshot == first.model_snapshot
        assert set(await session.scalars(select(ConversationEntry.thread_id))) == {first.id, second.id, other.id}


async def test_main_thread_is_unique_and_parent_must_belong_to_same_conversation(database: Database) -> None:
    main = await create_conversation(database)
    other = await create_conversation(database)
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(make_thread(main.conversation_id))
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(make_thread(main.conversation_id, kind="temporary", parent_id=other.id))


async def test_inherited_snapshot_and_new_quote_have_separate_provenance(database: Database) -> None:
    main = await create_conversation(database)
    original_run = make_run(main)
    source = make_entry(
        main.id,
        1,
        "assistant_message",
        {"version": 1, "blocks": [{"type": "text", "text": "回退后不复用序号。"}]},
        run_id=original_run.id,
    )
    temporary = make_thread(main.conversation_id, kind="temporary", parent_id=main.id)
    temporary.inheritance_mode = "prefix"
    temporary.inherited_through_sequence = 1
    temporary.last_sequence = 2
    inherited = make_entry(temporary.id, 1, source.kind, source.data)
    inherited.source_entry_id = source.id
    inherited.source_run_id = source.run_id

    question = UserMessageData.model_validate(
        {
            "version": 1,
            "blocks": [
                {
                    "type": "quote",
                    "source_thread_id": main.id,
                    "source_entry_id": source.id,
                    "block_index": 0,
                    "start": 3,
                    "text": "不复用序号",
                },
                {"type": "text", "text": "为什么？"},
            ],
        }
    )
    quote = question.blocks[0]
    assert isinstance(quote, QuoteBlock)
    check_quote_source(quote, validate_entry_data(source.kind, source.data))
    local_run = make_run(temporary, sequence=2)
    message = make_entry(
        temporary.id, 2, "user_message", dump_entry_data("user_message", question), run_id=local_run.id
    )
    async with database.transaction() as session:
        await session.execute(
            update(ConversationThread).where(ConversationThread.id == main.id).values(last_sequence=1)
        )
        session.add(temporary)
        await session.flush()
        session.add_all([original_run, local_run])
        await session.flush()
        session.add_all([source, inherited, message])

    async with database.transaction() as session:
        history = select(ConversationEntry).where(ConversationEntry.thread_id == temporary.id)
        copy, local = (await session.scalars(history.order_by(ConversationEntry.sequence))).all()
        assert (copy.source_entry_id, copy.source_run_id, copy.run_id) == (source.id, source.run_id, None)
        assert copy.data == source.data
        assert local.source_entry_id is local.source_run_id is None
        assert local.run_id == message.run_id
        assert local.data == question.model_dump(mode="json")
        assert validate_entry_data(local.kind, local.data) == question


class _SequenceReview(BaseModel):
    can_reuse: bool


async def test_temporary_thread_delegates_to_subagent_and_delivers_only_once(database: Database) -> None:
    main = await create_conversation(database)
    temporary = make_thread(main.conversation_id, kind="temporary", parent_id=main.id)
    child = make_thread(main.conversation_id, kind="subagent", parent_id=temporary.id)
    delivery_id = uuid7()
    parent = make_run(temporary)
    delegated = make_run(child, kind="agent_task", parent_run_id=parent.id, parent_step_id=uuid7())
    schemas = {"sequence_review.v1": _SequenceReview}
    delegated.input_data["result_schema"] = "sequence_review.v1"
    delegated.status = "completed"
    delegated.started_at = delegated.finished_at = datetime.now(UTC)
    delegated.result_data = {
        "version": 1,
        "entry_sequence": 2,
        "structured_output": {"schema_key": "sequence_review.v1", "data": {"can_reuse": False}},
    }
    columns = dump_run_data(run_payload(delegated), schemas=schemas)
    sender = {"version": 1, "sender_kind": "temporary", "sender_title": temporary.title}
    task = {**sender, "blocks": [{"type": "text", "text": "核对回退后的序号。"}]}
    answer = {"version": 1, "blocks": [{"type": "text", "text": "序号不会复用。"}]}
    summary = {**sender, "blocks": [{"type": "text", "text": "已核对序号。"}]}

    async with database.transaction() as session:
        session.add(temporary)
        await session.flush()
        session.add_all([child, parent])
        await session.flush()
        session.add(delegated)
        await session.flush()
        session.add(make_entry(child.id, 1, "agent_task", task, run_id=delegated.id, sender_thread_id=temporary.id))
        session.add(make_entry(child.id, 2, "assistant_message", answer, run_id=delegated.id))
        session.add(
            make_entry(main.id, 1, "thread_message", summary, sender_thread_id=temporary.id, delivery_id=delivery_id)
        )

    # 使用不同序号，确保拒绝重试的是投递唯一约束。
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            retry = make_entry(
                main.id, 2, "thread_message", summary, sender_thread_id=temporary.id, delivery_id=delivery_id
            )
            session.add(retry)

    async with database.transaction() as session:
        rows = await session.scalars(select(ConversationEntry).where(ConversationEntry.thread_id == main.id))
        message = rows.one()
        assert message.data == summary
        assert message.sender_thread_id == temporary.id and message.delivery_id == delivery_id
        assert message.run_id is message.source_entry_id is None
        history = select(ConversationEntry).where(ConversationEntry.thread_id == child.id)
        entries = (await session.scalars(history.order_by(ConversationEntry.sequence))).all()
        assert [(row.kind, row.run_id, row.data) for row in entries] == [
            ("agent_task", delegated.id, task),
            ("assistant_message", delegated.id, answer),
        ]
        saved = await session.get(ConversationRun, delegated.id)
        assert saved is not None and saved.parent_run_id == parent.id
        data = validate_run_data(run_payload(saved), schemas=schemas)
        assert isinstance(data, AgentTaskRunData) and data.result_data is not None
        assert (data.input_data.entry_sequence, data.result_data.entry_sequence) == tuple(
            row.sequence for row in entries
        )
        assert data.result_data.structured_output is not None
        assert data.result_data.structured_output.data == {"can_reuse": False}
        assert dump_run_data(data, schemas=schemas) == columns


async def _history_for_compaction(database: Database) -> ConversationThread:
    main = await create_conversation(database)
    run = make_run(main)
    message = {"version": 1, "blocks": [{"type": "text", "text": "分支保留选中的消息。"}]}
    async with database.transaction() as session:
        main.last_sequence = 1
        session.add_all([main, run])
        await session.flush()
        session.add(make_entry(main.id, 1, "user_message", message, run_id=run.id))
    return main


def _compaction(thread_id: UUID) -> ConversationContextCompaction:
    return ConversationContextCompaction(
        id=uuid7(),
        thread_id=thread_id,
        step_id=uuid7(),
        trigger="automatic",
        scope="thread",
        through_sequence=1,
        summary="分支继承包含选中消息的历史前缀。",
        created_at=datetime.now(UTC),
    )


async def _store_compaction_steps(
    database: Database, run: ConversationRun, *results: ConversationContextCompaction
) -> None:
    # 先建立真实的步骤和覆盖边界，避免无关的外键错误掩盖摘要约束失效。
    run.started_at = run.started_at or datetime.now(UTC)
    attempt = make_attempt(run.id, started_at=run.started_at)
    if run.status == "completed":
        attempt.status = "completed"
        attempt.lease_token = attempt.lease_expires_at = None
        attempt.finished_at = run.finished_at
    else:
        run.status = "running"

    steps: list[ConversationRunStep] = []
    for result in results:
        if result.through_step_id is not None:
            boundary = make_step(attempt, len(steps) + 1, step_id=result.through_step_id)
            boundary.result_data = {"version": 1, "finish_reason": "stop"}
            steps.append(boundary)
        step = make_step(
            attempt, len(steps) + 1, kind="context_compaction", name="summarize_context", step_id=result.step_id
        )
        step.input_data = {"version": 1, "trigger": result.trigger, "scope": result.scope}
        step.result_data = {"version": 1, "outcome": "compacted", "compaction_id": str(result.id)}
        steps.append(step)

    if not results:
        check = make_step(attempt, 1, kind="context_compaction", name="summarize_context")
        check.result_data = run.result_data
        steps.append(check)
    for step in steps:
        step.status = "completed"
        step.finished_at = run.finished_at or datetime.now(UTC)
    run.last_step_no = len(steps)
    async with database.transaction() as session:
        session.add(run)
        await session.flush()
        session.add(attempt)
        await session.flush()
        session.add_all(steps)


async def test_manual_compaction_can_finish_without_summary_or_marker(database: Database) -> None:
    main = await _history_for_compaction(database)
    run = make_run(main, kind="context_compaction")
    run.status = "completed"
    run.started_at = run.finished_at = datetime.now(UTC)
    run.result_data = {"version": 1, "outcome": "skipped", "reason": "insufficient_history"}
    await _store_compaction_steps(database, run)

    async with database.transaction() as session:
        saved = await session.get(ConversationRun, run.id)
        assert saved is not None and saved.status == "completed"
        result = validate_run_data(run_payload(saved)).result_data
        assert isinstance(result, SkippedResult) and result.reason == "insufficient_history"
        step = (await session.scalars(select(ConversationRunStep))).one()
        assert step.status == "completed" and step.result_data == saved.result_data
        assert (await session.scalars(select(ConversationContextCompaction.id))).all() == []
        assert (await session.scalars(select(ConversationEntry.kind))).all() == ["user_message"]


async def test_manual_compaction_preserves_history_and_keeps_summary_out_of_marker(database: Database) -> None:
    main = await _history_for_compaction(database)
    run = make_run(main, kind="context_compaction")
    run.started_at = datetime.now(UTC)
    usage = ContextTokenUsage(before=12000, after=3000, source="estimated")
    marker = dump_entry_data(
        "context_compacted",
        {"version": 1, "trigger": "manual", "through_sequence": 1, "token_usage": usage},
    )
    result = _compaction(main.id)
    result.trigger = "manual"
    result.entry_sequence = 2
    result.token_usage = usage.model_dump(mode="json")
    run.status = "completed"
    run.finished_at = datetime.now(UTC)
    run.result_data = {"version": 1, "outcome": "compacted", "compaction_id": str(result.id)}
    await _store_compaction_steps(database, run, result)
    async with database.transaction() as session:
        main.last_sequence = 2
        session.add(main)
        session.add(make_entry(main.id, 2, "context_compacted", marker))
        await session.flush()
        session.add(result)

    async with database.transaction() as session:
        saved = await session.get(ConversationContextCompaction, result.id)
        assert saved is not None
        assert (saved.thread_id, saved.step_id, saved.created_at) == (main.id, result.step_id, result.created_at)
        assert (saved.trigger, saved.scope, saved.through_sequence, saved.entry_sequence) == ("manual", "thread", 1, 2)
        assert saved.base_compaction_id is saved.through_step_id is None
        assert saved.summary == result.summary
        history = select(ConversationEntry).where(ConversationEntry.thread_id == main.id)
        original, notice = (await session.scalars(history.order_by(ConversationEntry.sequence))).all()
        assert original.sequence == saved.through_sequence and original.superseded_at is None
        assert notice.sequence == saved.entry_sequence and notice.kind == "context_compacted"
        assert notice.run_id is None
        completed = await session.get(ConversationRun, run.id)
        assert completed is not None and completed.status == "completed"
        assert completed.result_data == {"version": 1, "outcome": "compacted", "compaction_id": str(saved.id)}
        step = await session.get(ConversationRunStep, saved.step_id)
        assert step is not None and (step.kind, step.run_id) == ("context_compaction", completed.id)
        assert step.result_data == completed.result_data
        data = validate_run_data(run_payload(completed))
        assert isinstance(data, CompactionRunData) and isinstance(data.result_data, CompactedResult)
        assert data.result_data.compaction_id == saved.id
        assert data.input_data.history_through_sequence == saved.through_sequence
        assert notice.data == marker and "summary" not in notice.data
        assert saved.token_usage == notice.data["token_usage"] == usage.model_dump(mode="json")

    await _check_manual_compaction_references(database, main, original, notice)


async def _check_manual_compaction_references(
    database: Database, main: ConversationThread, original: ConversationEntry, notice: ConversationEntry
) -> None:
    # 提示和历史边界均受联合外键保护。
    for entry in (original, notice):
        with pytest.raises(DatabaseConstraintError):
            async with database.transaction() as session:
                await session.execute(delete(ConversationEntry).where(ConversationEntry.id == entry.id))

    duplicate = _compaction(main.id)
    duplicate.trigger = "manual"
    duplicate.entry_sequence = 2
    await _store_compaction_steps(database, make_run(main, kind="context_compaction"), duplicate)
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(duplicate)


async def test_manual_compaction_cannot_be_run_scoped_even_with_a_marker(database: Database) -> None:
    main = await _history_for_compaction(database)
    marker = dump_entry_data("context_compacted", {"version": 1, "trigger": "manual", "through_sequence": 1})
    result = _compaction(main.id)
    result.entry_sequence = 2
    result.trigger = "manual"
    result.scope = "run"
    result.through_step_id = uuid7()
    await _store_compaction_steps(database, make_run(main, kind="context_compaction"), result)
    with pytest.raises(DatabaseConstraintError) as failure:
        async with database.transaction() as session:
            main.last_sequence = 2
            session.add(main)
            session.add(make_entry(main.id, 2, "context_compacted", marker))
            await session.flush()
            session.add(result)
    assert "ck_conversation_context_compactions_trigger_valid" in str(failure.value.driver_exception)


async def test_automatic_compactions_keep_independent_results_without_markers(database: Database) -> None:
    main = await _history_for_compaction(database)
    first = _compaction(main.id)
    second = _compaction(main.id)
    second.base_compaction_id = first.id
    second.summary = "再次压缩后的完整摘要。"
    steps_only = _compaction(main.id)
    steps_only.scope = "run"
    steps_only.through_sequence = None
    steps_only.through_step_id = uuid7()
    mixed = _compaction(main.id)
    mixed.scope = "run"
    mixed.through_step_id = uuid7()
    mixed.base_compaction_id = steps_only.id
    await _store_compaction_steps(database, make_run(main), first, second, steps_only, mixed)
    async with database.transaction() as session:
        session.add_all([first, steps_only])
        await session.flush()
        session.add_all([second, mixed])

    async with database.transaction() as session:
        rows = {row.id: row for row in await session.scalars(select(ConversationContextCompaction))}
        assert set(rows) == {first.id, second.id, steps_only.id, mixed.id}
        assert all(row.entry_sequence is None and row.token_usage is None for row in rows.values())
        assert rows[first.id].summary == first.summary
        assert rows[second.id].base_compaction_id == first.id
        assert rows[second.id].summary == second.summary
        assert rows[steps_only.id].through_sequence is None
        assert rows[steps_only.id].through_step_id == steps_only.through_step_id
        assert rows[mixed.id].through_sequence == 1 and rows[mixed.id].base_compaction_id == steps_only.id
        assert (await session.scalars(select(ConversationEntry.kind))).all() == ["user_message"]

    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await session.delete(first)

    # 生成摘要的步骤和被覆盖的最后一个步骤都不能删除。
    for step_id in (mixed.step_id, mixed.through_step_id):
        with pytest.raises(DatabaseConstraintError):
            async with database.transaction() as session:
                await session.execute(delete(ConversationRunStep).where(ConversationRunStep.id == step_id))


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"trigger": "unknown"}, "trigger_valid"),
        ({"trigger": "manual"}, "trigger_valid"),
        ({"scope": "unknown"}, "scope_valid"),
        ({"scope": "run"}, "scope_valid"),
        ({"through_step_id": UUID(int=2)}, "scope_valid"),
        ({"scope": "run", "through_step_id": UUID(int=1)}, "scope_valid"),
        ({"through_sequence": None}, "scope_valid"),
        ({"through_sequence": 0}, "through_sequence_valid"),
        ({"entry_sequence": 1}, "entry_sequence_valid"),
        (
            {"scope": "run", "through_step_id": UUID(int=2), "through_sequence": None, "entry_sequence": 1},
            "entry_sequence_valid",
        ),
        ({"base_compaction_id": UUID(int=3)}, "base_compaction_valid"),
        ({"summary": "   "}, "summary_not_blank"),
    ],
)
async def test_invalid_compaction_is_rejected_by_its_check(
    database: Database, changes: dict[str, object], constraint: str
) -> None:
    main = await _history_for_compaction(database)
    source = _compaction(main.id)
    source.step_id = UUID(int=1)
    source.scope = "run"
    source.through_step_id = UUID(int=2)
    await _store_compaction_steps(database, make_run(main), source)
    values = {
        "id": UUID(int=3),
        "thread_id": main.id,
        "step_id": UUID(int=1),
        "scope": "thread",
        "trigger": "automatic",
        "through_sequence": 1,
        "summary": "有效摘要",
        "created_at": datetime.now(UTC),
        **changes,
    }
    with pytest.raises(DatabaseConstraintError) as failure:
        async with database.transaction() as session:
            await session.execute(insert(ConversationContextCompaction).values(values))
    assert f"ck_conversation_context_compactions_{constraint}" in str(failure.value.driver_exception)


async def test_compaction_cannot_reuse_another_threads_history_or_another_scopes_summary(database: Database) -> None:
    first = await _history_for_compaction(database)
    second = await create_conversation(database)
    base = _compaction(first.id)
    base.entry_sequence = 2
    wrong_scope = _compaction(first.id)
    wrong_scope.scope = "run"
    wrong_scope.through_step_id = uuid7()
    wrong_scope.base_compaction_id = base.id
    await _store_compaction_steps(database, make_run(first), base, wrong_scope)
    marker = dump_entry_data("context_compacted", {"version": 1, "trigger": "automatic", "through_sequence": 1})
    async with database.transaction() as session:
        first.last_sequence = 2
        session.add(first)
        session.add(make_entry(first.id, 2, "context_compacted", marker))
        await session.flush()
        session.add(base)

    # 第二个线程还没有历史，只有第一个线程存在序号 1。
    missing_history = _compaction(second.id)
    foreign_marker = _compaction(second.id)
    foreign_marker.entry_sequence = 2
    foreign_base = _compaction(second.id)
    foreign_base.base_compaction_id = base.id
    await _store_compaction_steps(database, make_run(second), missing_history, foreign_marker, foreign_base)
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(missing_history)

    async with database.transaction() as session:
        data = {"version": 1, "blocks": [{"type": "text", "text": "另一个线程的内容。"}]}
        second.last_sequence = 1
        run = make_run(second)
        session.add_all([second, run])
        await session.flush()
        session.add(make_entry(second.id, 1, "user_message", data, run_id=run.id))

    for invalid in (foreign_marker, foreign_base, wrong_scope):
        with pytest.raises(DatabaseConstraintError):
            async with database.transaction() as session:
                session.add(invalid)


@pytest.mark.parametrize("missing", ["step_id", "through_step_id"])
async def test_compaction_needs_existing_source_and_boundary_steps(database: Database, missing: str) -> None:
    main = await _history_for_compaction(database)
    result = _compaction(main.id)
    result.scope = "run"
    result.through_step_id = uuid7()
    await _store_compaction_steps(database, make_run(main), result)
    if missing == "step_id":
        result.step_id = uuid7()
    else:
        result.through_step_id = uuid7()
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(result)


async def test_duplicate_step_rolls_back_new_marker_and_sequence(database: Database) -> None:
    main = await _history_for_compaction(database)
    first = _compaction(main.id)
    await _store_compaction_steps(database, make_run(main), first)
    async with database.transaction() as session:
        session.add(first)

    retry = _compaction(main.id)
    retry.step_id = first.step_id
    retry.entry_sequence = 2
    marker = dump_entry_data("context_compacted", {"version": 1, "trigger": "automatic", "through_sequence": 1})
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await session.execute(
                update(ConversationThread).where(ConversationThread.id == main.id).values(last_sequence=2)
            )
            session.add(make_entry(main.id, 2, "context_compacted", marker))
            await session.flush()
            session.add(retry)

    async with database.transaction() as session:
        assert (await session.scalars(select(ConversationContextCompaction.id))).all() == [first.id]
        assert (await session.scalars(select(ConversationEntry.sequence))).all() == [1]
        assert (await session.scalars(select(ConversationThread.last_sequence))).all() == [1]
