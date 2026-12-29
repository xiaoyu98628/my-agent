"""在隔离数据库中验证线程归属、历史顺序、执行关联、跨线程投递和事务回滚。"""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid7

import pytest
from sqlalchemy import select, update

from app.conversation.entry_data import (
    EntryKind,
    QuoteBlock,
    ThreadKind,
    UserMessageData,
    check_quote_source,
    dump_entry_data,
    validate_entry_data,
)
from app.conversation.persistence.models import Conversation, ConversationEntry, ConversationThread
from app.storage.database import Database
from app.storage.errors import DatabaseConstraintError

pytestmark = pytest.mark.asyncio


def _snapshot(name: str) -> dict[str, object]:
    return {
        "model_id": str(uuid7()),
        "provider_id": str(uuid7()),
        "remote_model_id": name,
        "display_name": name,
    }


def _thread(conversation_id: UUID, *, kind: ThreadKind = "main", parent_id: UUID | None = None) -> ConversationThread:
    now = datetime.now(UTC)
    return ConversationThread(
        id=uuid7(),
        conversation_id=conversation_id,
        kind=kind,
        parent_thread_id=parent_id,
        title=None if kind == "main" else "测试子线程",
        title_source=None if kind == "main" else "generated",
        inheritance_mode="none",
        agent_snapshot={"version": 1},
        model_snapshot=_snapshot("模型 A"),
        created_at=now,
        updated_at=now,
    )


async def _create_conversation(database: Database) -> ConversationThread:
    now = datetime.now(UTC)
    conversation = Conversation(
        id=uuid7(),
        title="测试会话",
        created_at=now,
        updated_at=now,
    )
    main = _thread(conversation.id)
    async with database.transaction() as session:
        session.add(conversation)
        await session.flush()
        session.add(main)
    return main


def _entry(
    thread_id: UUID,
    sequence: int,
    kind: EntryKind,
    data: Mapping[str, object],
    *,
    run_id: UUID | None = None,
    sender_thread_id: UUID | None = None,
    delivery_id: UUID | None = None,
) -> ConversationEntry:
    now = datetime.now(UTC)
    return ConversationEntry(
        id=uuid7(),
        thread_id=thread_id,
        run_id=run_id,
        sender_thread_id=sender_thread_id,
        delivery_id=delivery_id,
        sequence=sequence,
        kind=kind,
        data=dict(data),
        created_at=now,
        updated_at=now,
    )


async def test_new_conversation_defaults_and_independent_message_time(database: Database) -> None:
    main = await _create_conversation(database)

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
    main = await _create_conversation(database)
    run_id = uuid7()
    first, second = main.model_snapshot, _snapshot("模型 B")
    question = {"version": 1, "blocks": [{"type": "text", "text": "你好"}]}
    answer = {"version": 1, "blocks": [{"type": "text", "text": "你好，有什么可以帮忙的？"}]}
    forward = {"version": 1, "previous": first, "current": second}
    backward = {"version": 1, "previous": second, "current": first}
    async with database.transaction() as session:
        session.add_all(
            [
                _entry(main.id, 1, "user_message", question, run_id=run_id),
                _entry(main.id, 2, "assistant_message", answer, run_id=run_id),
                _entry(main.id, 3, "model_changed", forward),
                _entry(main.id, 4, "model_changed", backward),
            ]
        )

    history = select(ConversationEntry).where(ConversationEntry.thread_id == main.id)
    async with database.transaction() as session:
        rows = (await session.scalars(history.order_by(ConversationEntry.sequence))).all()
        assert [(row.sequence, row.kind, row.run_id, row.data) for row in rows] == [
            (1, "user_message", run_id, question),
            (2, "assistant_message", run_id, answer),
            (3, "model_changed", None, forward),
            (4, "model_changed", None, backward),
        ]


@pytest.mark.parametrize("kind", ["user_message", "assistant_message"])
async def test_each_run_allows_only_one_message_of_each_kind(
    database: Database, kind: Literal["user_message", "assistant_message"]
) -> None:
    main = await _create_conversation(database)
    run_id = uuid7()
    data = {"version": 1, "blocks": [{"type": "text", "text": "消息"}]}
    async with database.transaction() as session:
        session.add(_entry(main.id, 1, kind, data, run_id=run_id))
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(_entry(main.id, 2, kind, data, run_id=run_id))


async def test_sequence_is_local_to_thread_and_duplicate_rolls_back_update(database: Database) -> None:
    first = await _create_conversation(database)
    second = _thread(first.conversation_id, kind="temporary", parent_id=first.id)
    other = await _create_conversation(database)
    async with database.transaction() as session:
        session.add(second)

    message = {"version": 1, "blocks": [{"type": "text", "text": "第一条"}]}
    async with database.transaction() as session:
        for row in (first, second, other):
            session.add(_entry(row.id, 1, "user_message", message, run_id=uuid7()))
        await session.execute(update(ConversationThread).values(last_sequence=1))

    target = _snapshot("模型 B")
    change = {"version": 1, "previous": first.model_snapshot, "current": target}
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await session.execute(
                update(ConversationThread)
                .where(ConversationThread.id == first.id)
                .values(model_snapshot=target, last_sequence=2)
            )
            session.add(_entry(first.id, 1, "model_changed", change))

    async with database.transaction() as session:
        saved = await session.get(ConversationThread, first.id)
        assert saved is not None and saved.last_sequence == 1
        assert saved.model_snapshot == first.model_snapshot
        assert set(await session.scalars(select(ConversationEntry.thread_id))) == {first.id, second.id, other.id}


async def test_main_thread_is_unique_and_parent_must_belong_to_same_conversation(database: Database) -> None:
    main = await _create_conversation(database)
    other = await _create_conversation(database)
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(_thread(main.conversation_id))
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(_thread(main.conversation_id, kind="temporary", parent_id=other.id))


async def test_inherited_snapshot_and_new_quote_have_separate_provenance(database: Database) -> None:
    main = await _create_conversation(database)
    source = _entry(
        main.id,
        1,
        "assistant_message",
        {"version": 1, "blocks": [{"type": "text", "text": "回退后不复用序号。"}]},
        run_id=uuid7(),
    )
    temporary = _thread(main.conversation_id, kind="temporary", parent_id=main.id)
    temporary.inheritance_mode = "prefix"
    temporary.inherited_through_sequence = 1
    temporary.last_sequence = 2
    inherited = _entry(temporary.id, 1, source.kind, source.data)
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
    message = _entry(temporary.id, 2, "user_message", dump_entry_data("user_message", question), run_id=uuid7())
    async with database.transaction() as session:
        await session.execute(
            update(ConversationThread).where(ConversationThread.id == main.id).values(last_sequence=1)
        )
        session.add(temporary)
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


async def test_temporary_thread_delegates_to_subagent_and_delivers_only_once(database: Database) -> None:
    main = await _create_conversation(database)
    temporary = _thread(main.conversation_id, kind="temporary", parent_id=main.id)
    child = _thread(main.conversation_id, kind="subagent", parent_id=temporary.id)
    delivery_id, run_id = uuid7(), uuid7()
    sender = {"version": 1, "sender_kind": "temporary", "sender_title": temporary.title}
    task = {**sender, "blocks": [{"type": "text", "text": "核对回退后的序号。"}]}
    answer = {"version": 1, "blocks": [{"type": "text", "text": "序号不会复用。"}]}
    summary = {**sender, "blocks": [{"type": "text", "text": "已核对序号。"}]}

    async with database.transaction() as session:
        session.add(temporary)
        await session.flush()
        session.add(child)
        await session.flush()
        session.add(_entry(child.id, 1, "agent_task", task, run_id=run_id, sender_thread_id=temporary.id))
        session.add(_entry(child.id, 2, "assistant_message", answer, run_id=run_id))
        session.add(
            _entry(main.id, 1, "thread_message", summary, sender_thread_id=temporary.id, delivery_id=delivery_id)
        )

    # 使用不同序号，确保拒绝重试的是投递唯一约束。
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            retry = _entry(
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
        entries = await session.scalars(history.order_by(ConversationEntry.sequence))
        assert [(row.kind, row.run_id, row.data) for row in entries] == [
            ("agent_task", run_id, task),
            ("assistant_message", run_id, answer),
        ]
