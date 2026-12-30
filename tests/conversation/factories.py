"""为会话持久化测试构造线程、执行任务和历史条目。"""

from collections.abc import Mapping
from datetime import UTC, datetime
from uuid import UUID, uuid7

from app.conversation.entry_data import EntryKind, ThreadKind
from app.conversation.persistence.models import Conversation, ConversationEntry, ConversationRun, ConversationThread
from app.conversation.run_data import RunKind
from app.storage.database import Database


def model_ref(name: str) -> dict[str, object]:
    """生成模型切换条目使用的模型标识。"""
    return {
        "model_id": str(uuid7()),
        "provider_id": str(uuid7()),
        "remote_model_id": name,
        "display_name": name,
    }


def make_thread(
    conversation_id: UUID, *, kind: ThreadKind = "main", parent_id: UUID | None = None
) -> ConversationThread:
    """构造尚未入库的线程。"""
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
        model_snapshot=model_ref("模型 A"),
        created_at=now,
        updated_at=now,
    )


async def create_conversation(database: Database) -> ConversationThread:
    """在隔离库中创建会话并返回其主线程。"""
    now = datetime.now(UTC)
    conversation = Conversation(
        id=uuid7(),
        title="测试会话",
        created_at=now,
        updated_at=now,
    )
    main = make_thread(conversation.id)
    async with database.transaction() as session:
        session.add(conversation)
        await session.flush()
        session.add(main)
    return main


def make_entry(
    thread_id: UUID,
    sequence: int,
    kind: EntryKind,
    data: Mapping[str, object],
    *,
    run_id: UUID | None = None,
    sender_thread_id: UUID | None = None,
    delivery_id: UUID | None = None,
) -> ConversationEntry:
    """构造历史条目，由调用者明确选择本地执行或继承来源。"""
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


def make_run(
    thread: ConversationThread,
    *,
    kind: RunKind = "chat",
    sequence: int = 1,
    parent_run_id: UUID | None = None,
    parent_step_id: UUID | None = None,
) -> ConversationRun:
    """构造待入队的任务，保留数据库默认状态和版本。"""
    now = datetime.now(UTC)
    boundary = "history_through_sequence" if kind == "context_compaction" else "entry_sequence"
    return ConversationRun(
        id=uuid7(),
        conversation_id=thread.conversation_id,
        thread_id=thread.id,
        kind=kind,
        parent_run_id=parent_run_id,
        parent_step_id=parent_step_id,
        request_id=uuid7(),
        input_data={"version": 1, boundary: sequence},
        model_snapshot={"version": 1, **thread.model_snapshot},
        agent_snapshot=dict(thread.agent_snapshot),
        created_at=now,
        updated_at=now,
    )
