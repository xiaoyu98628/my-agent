"""在隔离数据库中验证会话默认值、历史顺序、执行关联和事务回滚。"""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid7

import pytest
from sqlalchemy import select, update

from app.conversation.persistence.models import Conversation, ConversationEntry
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


def _conversation() -> Conversation:
    now = datetime.now(UTC)
    return Conversation(
        id=uuid7(),
        title="测试会话",
        model_snapshot=_snapshot("模型 A"),
        created_at=now,
        updated_at=now,
    )


def _entry(
    conversation_id: UUID,
    sequence: int,
    kind: Literal["user_message", "assistant_message", "model_changed"],
    data: Mapping[str, object],
    *,
    run_id: UUID | None = None,
) -> ConversationEntry:
    now = datetime.now(UTC)
    return ConversationEntry(
        id=uuid7(),
        conversation_id=conversation_id,
        run_id=run_id,
        sequence=sequence,
        kind=kind,
        data=dict(data),
        created_at=now,
        updated_at=now,
    )


async def test_new_conversation_defaults_and_independent_message_time(database: Database) -> None:
    conversation = _conversation()
    async with database.transaction() as session:
        session.add(conversation)

    async with database.transaction() as session:
        saved = await session.get(Conversation, conversation.id)
        assert saved is not None
        assert (saved.title_source, saved.revision, saved.last_sequence) == ("default", 1, 0)
        assert saved.last_message_at is saved.workspace_id is None
        assert saved.pinned_at is saved.archived_at is saved.deleted_at is None
        assert saved.model_snapshot == conversation.model_snapshot
        saved.last_message_at = saved.created_at + timedelta(minutes=1)
        saved.updated_at = saved.created_at + timedelta(minutes=2)
        saved.title_source = "manual"
        saved.title = "手动改名"

    async with database.transaction() as session:
        row = await session.get(Conversation, conversation.id)
        assert row is not None and row.title_source == "manual"
        assert row.last_message_at == conversation.created_at + timedelta(minutes=1)
        assert row.updated_at == conversation.created_at + timedelta(minutes=2)


async def test_history_keeps_both_model_changes_without_a_following_run(database: Database) -> None:
    conversation = _conversation()
    async with database.transaction() as session:
        session.add(conversation)

    cid, run_id = conversation.id, uuid7()
    first, second = conversation.model_snapshot, _snapshot("模型 B")
    question = {"version": 1, "blocks": [{"type": "text", "text": "你好"}]}
    answer = {"version": 1, "blocks": []}
    forward = {"version": 1, "previous": first, "current": second}
    backward = {"version": 1, "previous": second, "current": first}
    async with database.transaction() as session:
        session.add_all(
            [
                _entry(cid, 1, "user_message", question, run_id=run_id),
                _entry(cid, 2, "assistant_message", answer, run_id=run_id),
                _entry(cid, 3, "model_changed", forward),
                _entry(cid, 4, "model_changed", backward),
            ]
        )

    history = select(ConversationEntry).where(ConversationEntry.conversation_id == cid)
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
    conversation = _conversation()
    async with database.transaction() as session:
        session.add(conversation)
    run_id = uuid7()
    data = {"version": 1, "blocks": [{"type": "text", "text": "消息"}]}
    async with database.transaction() as session:
        session.add(_entry(conversation.id, 1, kind, data, run_id=run_id))
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            session.add(_entry(conversation.id, 2, kind, data, run_id=run_id))


async def test_sequence_is_local_to_conversation_and_duplicate_rolls_back_update(database: Database) -> None:
    first, second = _conversation(), _conversation()
    async with database.transaction() as session:
        session.add_all([first, second])

    message = {"version": 1, "blocks": [{"type": "text", "text": "第一条"}]}
    async with database.transaction() as session:
        for row in (first, second):
            session.add(_entry(row.id, 1, "user_message", message, run_id=uuid7()))
        await session.execute(update(Conversation).values(last_sequence=1))

    target = _snapshot("模型 B")
    change = {"version": 1, "previous": first.model_snapshot, "current": target}
    with pytest.raises(DatabaseConstraintError):
        async with database.transaction() as session:
            await session.execute(
                update(Conversation).where(Conversation.id == first.id).values(model_snapshot=target, last_sequence=2)
            )
            session.add(_entry(first.id, 1, "model_changed", change))

    async with database.transaction() as session:
        saved = await session.get(Conversation, first.id)
        assert saved is not None and saved.last_sequence == 1
        assert saved.model_snapshot == first.model_snapshot
        assert set(await session.scalars(select(ConversationEntry.conversation_id))) == {first.id, second.id}
