"""为会话持久化测试构造线程、历史条目、执行任务、尝试和步骤。"""

from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid7

from app.conversation.entry_data import EntryKind, ThreadKind
from app.conversation.persistence.models import (
    Conversation,
    ConversationEntry,
    ConversationRun,
    ConversationRunAttempt,
    ConversationRunStep,
    ConversationThread,
)
from app.conversation.run_data import AttemptStartReason, RunKind, StepKind
from app.storage.database import Database


def model_ref(name: str) -> dict[str, object]:
    """生成模型切换条目使用的模型标识。"""
    return {
        "model_id": str(uuid7()),
        "provider_id": str(uuid7()),
        "remote_model_id": name,
        "display_name": name,
    }


def run_model_snapshot(reference: Mapping[str, object]) -> dict[str, object]:
    """在模型身份上补齐执行时的供应商、能力及生效参数。"""
    return {
        **reference,
        "version": 1,
        "model_revision": 5,
        "provider_revision": 3,
        "provider_name": "测试供应商",
        "protocol": "chat_completions",
        "context_window": 65536,
        "max_output_tokens": 8192,
        "capabilities": {"version": 1, "input_modalities": ["text"], "streaming": True},
        "parameters": {"version": 1, "max_tokens": 4096},
    }


def agent_snapshot(role_key: str = "default") -> dict[str, object]:
    """主助手可委派审查任务，压缩角色没有工具和委派能力。"""
    delegate = role_key == "default"
    return {
        "version": 1,
        "role_key": role_key,
        "role_revision": 2,
        "display_name": "测试角色",
        "instructions": "完成指定任务，保留判断依据。",
        "tool_names": [] if role_key == "context_compactor" else ["read_file"],
        "delegation": {"enabled": delegate, "allowed_roles": ["reviewer"] if delegate else []},
        "limits": {"max_steps": 30, "max_delegation_depth": 1 if delegate else 0},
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
        agent_snapshot=agent_snapshot("reviewer" if kind == "subagent" else "default"),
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
    role = agent_snapshot("context_compactor") if kind == "context_compaction" else deepcopy(thread.agent_snapshot)
    return ConversationRun(
        id=uuid7(),
        conversation_id=thread.conversation_id,
        thread_id=thread.id,
        kind=kind,
        parent_run_id=parent_run_id,
        parent_step_id=parent_step_id,
        request_id=uuid7(),
        input_data={"version": 1, boundary: sequence},
        model_snapshot=run_model_snapshot(thread.model_snapshot),
        agent_snapshot=role,
        created_at=now,
        updated_at=now,
    )


def make_attempt(
    run_id: UUID,
    *,
    number: int = 1,
    reason: AttemptStartReason = "initial",
    checkpoint: str | None = None,
    started_at: datetime | None = None,
) -> ConversationRunAttempt:
    """构造持有一分钟执行租约的尝试。"""
    start = started_at or datetime.now(UTC)
    return ConversationRunAttempt(
        id=uuid7(),
        run_id=run_id,
        attempt_no=number,
        start_reason=reason,
        resume_checkpoint_id=checkpoint,
        status="running",
        lease_token=uuid7(),
        lease_expires_at=start + timedelta(minutes=1),
        started_at=start,
        created_at=start,
        updated_at=start,
    )


def make_step(
    attempt: ConversationRunAttempt,
    number: int,
    *,
    kind: StepKind = "model_call",
    name: str = "chat_completion",
    step_id: UUID | None = None,
    parent_id: UUID | None = None,
    retry_of: ConversationRunStep | None = None,
) -> ConversationRunStep:
    """构造运行中的步骤，重试沿用同一逻辑操作的标识。"""
    identifier = step_id or uuid7()
    return ConversationRunStep(
        id=identifier,
        run_id=attempt.run_id,
        attempt_id=attempt.id,
        step_no=number,
        parent_step_id=parent_id,
        retry_of_step_id=retry_of.id if retry_of else None,
        operation_id=retry_of.operation_id if retry_of else identifier,
        kind=kind,
        name=name,
        status="running",
        input_data={"version": 1},
        created_at=attempt.started_at,
        started_at=attempt.started_at,
        updated_at=attempt.started_at,
    )


def run_payload(run: ConversationRun) -> dict[str, object]:
    """取出 ORM 记录中参与联合校验的六列，保留数据库实际读回的状态。"""
    return {
        "kind": run.kind,
        "status": run.status,
        "input_data": run.input_data,
        "result_data": run.result_data,
        "model_snapshot": run.model_snapshot,
        "agent_snapshot": run.agent_snapshot,
    }
