"""定义会话、历史条目和独立分支快照的数据库映射。"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.conversation.entry_data import EntryKind, ThreadKind
from app.storage.orm.base import Base
from app.storage.orm.mixins import (
    ArchivedAtMixin,
    CreatedAtMixin,
    DeletedAtMixin,
    PinnedAtMixin,
    RevisionMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)
from app.storage.orm.types import UTCDateTime


class Conversation(
    UUIDPrimaryKeyMixin,
    PinnedAtMixin,
    ArchivedAtMixin,
    TimestampMixin,
    DeletedAtMixin,
    RevisionMixin,
    Base,
):
    """保存用户会话的工作区归属、标题和生命周期状态。"""

    __tablename__ = "conversations"

    __table_args__ = (
        RevisionMixin.revision_constraint(),
        CheckConstraint(
            "length(trim(title)) > 0",
            name="title_not_blank",
        ),
        CheckConstraint(
            "title_source IN ('default', 'manual', 'generated')",
            name="title_source_valid",
        ),
        CheckConstraint(
            "branch_title_number IS NULL OR ("
            "title_source = 'generated' AND branch_title_number >= 2 AND "
            "branch_title_number = CAST(branch_title_number AS BIGINT))",
            name="branch_title_number_valid",
        ),
        {"comment": "会话"},
    )

    workspace_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "workspaces.id",
            name="fk_conversations_workspace_id_workspaces_id",
            ondelete="RESTRICT",
        ),
        index=True,
        comment="所属工作区 ID，空表示未关联工作区",
    )
    title: Mapped[str] = mapped_column(
        Text(),
        comment="会话标题正文，不含系统分配的分支编号",
    )
    title_source: Mapped[Literal["default", "manual", "generated"]] = mapped_column(
        Text(),
        server_default="default",
        comment="标题来源，默认、手动或自动生成",
    )
    branch_title_number: Mapped[int | None] = mapped_column(
        BigInteger(),
        comment="自动分配的标题编号，手动改名后清空",
    )
    last_message_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="最后一条有效消息的时间，用于会话列表排序",
    )


class ConversationThread(UUIDPrimaryKeyMixin, TimestampMixin, RevisionMixin, Base):
    """保存独立对话线程、创建时的继承方式和当前运行配置。"""

    __tablename__ = "conversation_threads"

    __table_args__ = (
        RevisionMixin.revision_constraint(),
        UniqueConstraint("conversation_id", "id"),
        ForeignKeyConstraint(
            ["conversation_id", "parent_thread_id"],
            ["conversation_threads.conversation_id", "conversation_threads.id"],
            name="fk_conversation_threads_parent",
        ),
        Index(
            "uq_conversation_threads_main",
            "conversation_id",
            unique=True,
            sqlite_where=text("kind = 'main'"),
            postgresql_where=text("kind = 'main'"),
        ),
        Index(None, "conversation_id", "parent_thread_id"),
        CheckConstraint(
            "(kind = 'main' AND parent_thread_id IS NULL AND closed_at IS NULL) OR "
            "(kind IN ('temporary', 'subagent') AND parent_thread_id IS NOT NULL "
            "AND parent_thread_id <> id AND forked_from_thread_id IS NULL)",
            name="parent_valid",
        ),
        CheckConstraint(
            "(kind = 'main' AND title IS NULL AND title_source IS NULL) OR "
            "(kind <> 'main' AND title IS NOT NULL AND length(trim(title)) > 0 "
            "AND title_source IS NOT NULL AND title_source IN ('default', 'manual', 'generated'))",
            name="title_valid",
        ),
        CheckConstraint(
            "kind <> 'temporary' OR inheritance_mode IN ('none', 'prefix')",
            name="temporary_inheritance_valid",
        ),
        CheckConstraint(
            "last_sequence >= 0 AND last_sequence = CAST(last_sequence AS BIGINT)",
            name="last_sequence_valid",
        ),
        CheckConstraint(
            "(inheritance_mode = 'none' AND inherited_through_sequence IS NULL) OR "
            "(inheritance_mode IN ('prefix', 'selected') AND "
            "inherited_through_sequence IS NOT NULL AND "
            "inherited_through_sequence BETWEEN 1 AND last_sequence AND "
            "inherited_through_sequence = CAST(inherited_through_sequence AS BIGINT))",
            name="inheritance_valid",
        ),
        # 来源永久删除时，仍保留分支的继承方式和边界。
        CheckConstraint(
            "kind <> 'main' OR "
            "(inheritance_mode = 'none' AND forked_from_thread_id IS NULL) OR "
            "(inheritance_mode = 'prefix' AND inherited_through_sequence > 0 "
            "AND (forked_from_thread_id IS NULL OR forked_from_thread_id <> id))",
            name="fork_valid",
        ),
        {"comment": "会话内的独立对话线程"},
    )

    conversation_id: Mapped[UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="RESTRICT"),
        comment="所属会话 ID",
    )
    kind: Mapped[ThreadKind] = mapped_column(
        Text(),
        comment="线程类型",
    )
    parent_thread_id: Mapped[UUID | None] = mapped_column(
        comment="同一会话内的直属父线程 ID",
    )
    forked_from_thread_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("conversation_threads.id", ondelete="SET NULL"),
        index=True,
        comment="独立分支的直接来源线程 ID，来源删除后为空",
    )
    inheritance_mode: Mapped[Literal["none", "prefix", "selected"]] = mapped_column(
        Text(),
        comment="创建线程时复制历史的方式",
    )
    inherited_through_sequence: Mapped[int | None] = mapped_column(
        BigInteger(),
        comment="继承前缀的截止序号或选中条目的最大序号",
    )
    title: Mapped[str | None] = mapped_column(
        Text(),
        comment="子线程标题，主线程使用会话标题",
    )
    title_source: Mapped[Literal["default", "manual", "generated"] | None] = mapped_column(
        Text(),
        comment="子线程标题来源",
    )
    agent_snapshot: Mapped[dict[str, object]] = mapped_column(
        JSON(none_as_null=True),
        comment="版本化的角色配置快照，不含凭据和操作授权",
    )
    model_snapshot: Mapped[dict[str, object]] = mapped_column(
        JSON(none_as_null=True),
        comment="线程当前选择的模型快照，不含凭据",
    )
    last_sequence: Mapped[int] = mapped_column(
        BigInteger(),
        server_default=text("0"),
        comment="线程最后分配的条目序号，回退时不减小",
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="子线程关闭时间",
    )


class ConversationEntry(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """保存线程中可独立读取的历史条目及继承副本。"""

    __tablename__ = "conversation_entries"

    __table_args__ = (
        UniqueConstraint("thread_id", "sequence"),
        UniqueConstraint("run_id", "kind"),
        UniqueConstraint("thread_id", "source_entry_id"),
        UniqueConstraint("thread_id", "source_run_id", "kind"),
        UniqueConstraint("thread_id", "delivery_id"),
        CheckConstraint(
            "sequence >= 1 AND sequence = CAST(sequence AS BIGINT)",
            name="sequence_valid",
        ),
        CheckConstraint(
            "source_entry_id IS NULL OR source_entry_id <> id",
            name="source_entry_valid",
        ),
        CheckConstraint(
            "(kind IN ('user_message', 'assistant_message', 'agent_task') AND ("
            "    (run_id IS NOT NULL AND source_entry_id IS NULL AND source_run_id IS NULL) OR "
            "    (run_id IS NULL AND source_entry_id IS NOT NULL AND source_run_id IS NOT NULL)"
            ")) OR "
            "(kind IN ('model_changed', 'context_compacted', 'thread_message') "
            "AND run_id IS NULL AND source_run_id IS NULL)",
            name="kind_run_valid",
        ),
        CheckConstraint(
            "(kind IN ('thread_message', 'agent_task') AND sender_thread_id IS NOT NULL "
            "AND sender_thread_id <> thread_id) OR "
            "(kind NOT IN ('thread_message', 'agent_task') AND sender_thread_id IS NULL)",
            name="sender_valid",
        ),
        CheckConstraint(
            "(kind = 'thread_message' AND delivery_id IS NOT NULL) OR "
            "(kind <> 'thread_message' AND delivery_id IS NULL)",
            name="delivery_valid",
        ),
        {"comment": "线程历史条目"},
    )

    thread_id: Mapped[UUID] = mapped_column(
        ForeignKey("conversation_threads.id", ondelete="RESTRICT"),
        comment="所属线程 ID",
    )
    sequence: Mapped[int] = mapped_column(
        BigInteger(),
        comment="线程内单调递增的条目序号，允许间隔",
    )
    kind: Mapped[EntryKind] = mapped_column(
        Text(),
        comment="条目类型",
    )
    run_id: Mapped[UUID | None] = mapped_column(
        comment="本地消息或委派任务所属的执行 ID",
    )
    source_entry_id: Mapped[UUID | None] = mapped_column(
        comment="继承条目的最初原件 ID",
    )
    source_run_id: Mapped[UUID | None] = mapped_column(
        comment="继承条目的最初执行 ID",
    )
    sender_thread_id: Mapped[UUID | None] = mapped_column(
        comment="跨线程消息或委派任务的原发送线程 ID",
    )
    delivery_id: Mapped[UUID | None] = mapped_column(
        comment="跨线程消息的稳定投递 ID，重试时复用",
    )
    data: Mapped[dict[str, object]] = mapped_column(
        JSON(none_as_null=True),
        comment="按条目类型和版本校验的独立内容快照",
    )
    superseded_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="条目因编辑、重新生成或回退而退出有效历史的时间",
    )


class ConversationContextCompaction(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """保存一次成功压缩产生的完整摘要及其覆盖范围。"""

    __tablename__ = "conversation_context_compactions"

    __table_args__ = (
        UniqueConstraint("step_id"),
        UniqueConstraint("thread_id", "entry_sequence"),
        UniqueConstraint("thread_id", "scope", "id"),
        ForeignKeyConstraint(
            ["thread_id", "entry_sequence"],
            ["conversation_entries.thread_id", "conversation_entries.sequence"],
            name="fk_conversation_context_compactions_entry",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["thread_id", "through_sequence"],
            ["conversation_entries.thread_id", "conversation_entries.sequence"],
            name="fk_conversation_context_compactions_boundary",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["thread_id", "scope", "base_compaction_id"],
            [
                "conversation_context_compactions.thread_id",
                "conversation_context_compactions.scope",
                "conversation_context_compactions.id",
            ],
            name="fk_conversation_context_compactions_base",
            ondelete="RESTRICT",
        ),
        Index(None, "thread_id", "scope", "through_sequence", "created_at"),
        Index(None, "base_compaction_id"),
        CheckConstraint(
            "trigger = 'automatic' OR (trigger = 'manual' AND scope = 'thread' AND entry_sequence IS NOT NULL)",
            name="trigger_valid",
        ),
        CheckConstraint(
            "(scope = 'thread' AND through_sequence IS NOT NULL AND through_step_id IS NULL) OR "
            "(scope = 'run' AND through_step_id IS NOT NULL AND through_step_id <> step_id)",
            name="scope_valid",
        ),
        CheckConstraint(
            "through_sequence IS NULL OR "
            "(through_sequence >= 1 AND through_sequence = CAST(through_sequence AS BIGINT))",
            name="through_sequence_valid",
        ),
        CheckConstraint(
            "entry_sequence IS NULL OR (through_sequence IS NOT NULL AND "
            "entry_sequence > through_sequence AND entry_sequence = CAST(entry_sequence AS BIGINT))",
            name="entry_sequence_valid",
        ),
        CheckConstraint(
            "base_compaction_id IS NULL OR base_compaction_id <> id",
            name="base_compaction_valid",
        ),
        CheckConstraint(
            "length(trim(summary)) > 0",
            name="summary_not_blank",
        ),
        {"comment": "会话上下文压缩结果"},
    )

    thread_id: Mapped[UUID] = mapped_column(
        ForeignKey("conversation_threads.id", ondelete="RESTRICT"),
        comment="所属线程 ID",
    )
    step_id: Mapped[UUID] = mapped_column(
        comment="生成本次摘要的压缩步骤 ID",
    )
    entry_sequence: Mapped[int | None] = mapped_column(
        BigInteger(),
        comment="本线程中压缩提示的条目序号，未生成提示时为空",
    )
    trigger: Mapped[Literal["manual", "automatic"]] = mapped_column(
        Text(),
        comment="压缩触发方式，手动或自动",
    )
    scope: Mapped[Literal["thread", "run"]] = mapped_column(
        Text(),
        comment="摘要可用于整个线程或仅限当前执行",
    )
    through_sequence: Mapped[int | None] = mapped_column(
        BigInteger(),
        comment="摘要覆盖的最后一条历史条目序号，包含该条目",
    )
    through_step_id: Mapped[UUID | None] = mapped_column(
        comment="摘要覆盖的最后一个执行步骤 ID，包含该步骤",
    )
    base_compaction_id: Mapped[UUID | None] = mapped_column(
        comment="生成本次摘要时使用的上一份同范围压缩结果 ID",
    )
    summary: Mapped[str] = mapped_column(
        Text(),
        comment="可独立加载的完整上下文摘要",
    )
    token_usage: Mapped[dict[str, object] | None] = mapped_column(
        JSON(none_as_null=True),
        comment="压缩前后的上下文 Token 数及统计来源，未统计时为空",
    )
