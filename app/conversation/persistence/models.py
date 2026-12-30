"""定义会话、对话线程、历史条目、上下文压缩、执行任务、执行尝试和执行步骤的数据库映射。"""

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
from app.conversation.run_data import (
    AttemptStartReason,
    AttemptStatus,
    RunKind,
    RunStatus,
    RunWaitReason,
    StepKind,
    StepStatus,
)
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
        ForeignKeyConstraint(
            ["thread_id", "run_id"],
            ["conversation_runs.thread_id", "conversation_runs.id"],
            name="fk_conversation_entries_run",
            ondelete="RESTRICT",
        ),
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
        ForeignKey("conversation_run_steps.id", name="fk_conversation_context_compactions_step", ondelete="RESTRICT"),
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
        ForeignKey(
            "conversation_run_steps.id",
            name="fk_conversation_context_compactions_through_step",
            ondelete="RESTRICT",
        ),
        index=True,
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


class ConversationRun(UUIDPrimaryKeyMixin, TimestampMixin, RevisionMixin, Base):
    """保存一次执行任务的归属、配置快照、生命周期和最终结果。"""

    __tablename__ = "conversation_runs"

    __table_args__ = (
        RevisionMixin.revision_constraint(),
        UniqueConstraint("request_id"),
        UniqueConstraint("conversation_id", "id"),
        UniqueConstraint("thread_id", "id"),
        ForeignKeyConstraint(
            ["conversation_id", "thread_id"],
            ["conversation_threads.conversation_id", "conversation_threads.id"],
            name="fk_conversation_runs_thread",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["conversation_id", "parent_run_id"],
            ["conversation_runs.conversation_id", "conversation_runs.id"],
            name="fk_conversation_runs_parent",
            ondelete="RESTRICT",
        ),
        # 等待和取消清理期间仍占用线程，排队任务可并存。
        Index(
            "uq_conversation_runs_active_thread",
            "thread_id",
            unique=True,
            sqlite_where=text("status IN ('running', 'waiting', 'cancelling')"),
            postgresql_where=text("status IN ('running', 'waiting', 'cancelling')"),
        ),
        Index(None, "conversation_id", "created_at"),
        Index(None, "thread_id", "created_at"),
        Index(None, "parent_run_id"),
        Index(None, "parent_step_id"),
        Index(None, "status", "created_at"),
        CheckConstraint(
            "kind IN ('chat', 'agent_task', 'context_compaction')",
            name="kind_valid",
        ),
        CheckConstraint(
            "status IN ('queued', 'running', 'waiting', 'cancelling', 'completed', 'failed', 'cancelled')",
            name="status_valid",
        ),
        CheckConstraint(
            "(kind = 'agent_task' AND parent_run_id IS NOT NULL AND parent_step_id IS NOT NULL "
            "AND parent_run_id <> id) OR "
            "(kind <> 'agent_task' AND parent_run_id IS NULL AND parent_step_id IS NULL)",
            name="parent_valid",
        ),
        CheckConstraint(
            "(status = 'waiting' AND wait_reason IS NOT NULL AND "
            "wait_reason IN ('approval', 'user_input', 'child_runs', 'retry_backoff')) OR "
            "(status <> 'waiting' AND wait_reason IS NULL)",
            name="wait_reason_valid",
        ),
        CheckConstraint(
            "last_step_no >= 0 AND last_step_no = CAST(last_step_no AS BIGINT)",
            name="last_step_no_valid",
        ),
        CheckConstraint(
            "(status = 'completed' AND result_data IS NOT NULL) OR (status <> 'completed' AND result_data IS NULL)",
            name="result_valid",
        ),
        CheckConstraint(
            "(status = 'failed' AND error_code IS NOT NULL AND length(trim(error_code)) > 0 "
            "AND error_message IS NOT NULL AND length(trim(error_message)) > 0) OR "
            "(status <> 'failed' AND error_code IS NULL AND error_message IS NULL)",
            name="error_valid",
        ),
        # 排队阶段可直接失败或取消，此时没有首次执行时间。
        CheckConstraint(
            "(status = 'queued' AND started_at IS NULL AND cancel_requested_at IS NULL AND finished_at IS NULL) OR "
            "(status IN ('running', 'waiting') AND started_at IS NOT NULL "
            "AND cancel_requested_at IS NULL AND finished_at IS NULL) OR "
            "(status = 'cancelling' AND started_at IS NOT NULL "
            "AND cancel_requested_at IS NOT NULL AND finished_at IS NULL) OR "
            "(status = 'completed' AND started_at IS NOT NULL "
            "AND cancel_requested_at IS NULL AND finished_at IS NOT NULL) OR "
            "(status = 'failed' AND finished_at IS NOT NULL) OR "
            "(status = 'cancelled' AND cancel_requested_at IS NOT NULL AND finished_at IS NOT NULL)",
            name="lifecycle_valid",
        ),
        {"comment": "会话执行任务"},
    )

    conversation_id: Mapped[UUID] = mapped_column(
        comment="所属会话 ID",
    )
    thread_id: Mapped[UUID] = mapped_column(
        comment="执行任务的线程 ID",
    )
    kind: Mapped[RunKind] = mapped_column(
        Text(),
        comment="任务类型，普通对话、子 Agent 委派或手动上下文压缩",
    )
    parent_run_id: Mapped[UUID | None] = mapped_column(
        comment="发起委派的父执行 ID，独立任务为空",
    )
    parent_step_id: Mapped[UUID | None] = mapped_column(
        comment="父执行中发起委派的步骤 ID，独立任务为空",
    )
    request_id: Mapped[UUID] = mapped_column(
        comment="创建任务的幂等标识，同一请求重试时复用",
    )
    status: Mapped[RunStatus] = mapped_column(
        Text(),
        server_default="queued",
        comment="任务当前执行状态",
    )
    wait_reason: Mapped[RunWaitReason | None] = mapped_column(
        Text(),
        comment="任务当前的主要等待原因，仅等待期间有值",
    )
    input_data: Mapped[dict[str, object]] = mapped_column(
        JSON(none_as_null=True),
        comment="按任务类型和版本校验的执行输入",
    )
    result_data: Mapped[dict[str, object] | None] = mapped_column(
        JSON(none_as_null=True),
        comment="按任务类型和版本校验的最终结果，仅成功完成时有值",
    )
    model_snapshot: Mapped[dict[str, object]] = mapped_column(
        JSON(none_as_null=True),
        comment="任务创建时确定的模型配置及生效参数快照，不含凭据",
    )
    agent_snapshot: Mapped[dict[str, object]] = mapped_column(
        JSON(none_as_null=True),
        comment="任务创建时确定的角色及执行配置快照，不含操作授权",
    )
    last_step_no: Mapped[int] = mapped_column(
        BigInteger(),
        server_default=text("0"),
        comment="当前任务最后分配的步骤编号，跨执行尝试递增",
    )
    error_code: Mapped[str | None] = mapped_column(
        Text(),
        comment="任务最终失败的业务错误码",
    )
    error_message: Mapped[str | None] = mapped_column(
        Text(),
        comment="任务最终失败时可安全展示的错误摘要",
    )
    started_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="首次开始执行的时间，重试时保持不变",
    )
    cancel_requested_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="首次收到取消请求的时间",
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="任务完成、失败或取消的时间",
    )


class ConversationRunAttempt(UUIDPrimaryKeyMixin, TimestampMixin, RevisionMixin, Base):
    """保存单次执行尝试的生命周期、执行租约、恢复来源和结束原因。"""

    __tablename__ = "conversation_run_attempts"

    __table_args__ = (
        RevisionMixin.revision_constraint(),
        UniqueConstraint("run_id", "attempt_no"),
        # 供后续 Step 使用 (run_id, attempt_id) 联合外键校验归属。
        UniqueConstraint("run_id", "id"),
        # 等待审批、输入或子任务时仍占用尝试名额，但不持有执行租约。
        Index(
            "uq_conversation_run_attempts_active_run",
            "run_id",
            unique=True,
            sqlite_where=text("status IN ('running', 'waiting', 'cancelling')"),
            postgresql_where=text("status IN ('running', 'waiting', 'cancelling')"),
        ),
        Index(None, "status", "lease_expires_at"),
        Index(None, "retry_at"),
        CheckConstraint(
            "attempt_no >= 1 AND attempt_no = CAST(attempt_no AS BIGINT)",
            name="attempt_no_valid",
        ),
        CheckConstraint(
            "(attempt_no = 1 AND start_reason = 'initial' AND resume_checkpoint_id IS NULL) OR "
            "(attempt_no > 1 AND start_reason IN ('retry', 'recovery'))",
            name="start_reason_valid",
        ),
        CheckConstraint(
            "resume_checkpoint_id IS NULL OR length(trim(resume_checkpoint_id)) > 0",
            name="checkpoint_valid",
        ),
        CheckConstraint(
            "status IN ('running', 'waiting', 'cancelling', 'completed', 'failed', 'cancelled', 'interrupted')",
            name="status_valid",
        ),
        CheckConstraint(
            "(status IN ('running', 'cancelling') AND lease_token IS NOT NULL "
            "AND lease_expires_at IS NOT NULL AND lease_expires_at > started_at) OR "
            "(status NOT IN ('running', 'cancelling') AND lease_token IS NULL AND lease_expires_at IS NULL)",
            name="lease_valid",
        ),
        CheckConstraint(
            "(status IN ('failed', 'interrupted') AND error_code IS NOT NULL AND length(trim(error_code)) > 0 "
            "AND error_message IS NOT NULL AND length(trim(error_message)) > 0) OR "
            "(status NOT IN ('failed', 'interrupted') AND error_code IS NULL AND error_message IS NULL)",
            name="error_valid",
        ),
        CheckConstraint(
            "retry_at IS NULL OR (status IN ('failed', 'interrupted') "
            "AND finished_at IS NOT NULL AND retry_at >= finished_at)",
            name="retry_valid",
        ),
        CheckConstraint(
            "(status IN ('running', 'waiting', 'cancelling') AND finished_at IS NULL) OR "
            "(status IN ('completed', 'failed', 'cancelled', 'interrupted') "
            "AND finished_at IS NOT NULL AND finished_at >= started_at)",
            name="lifecycle_valid",
        ),
        {"comment": "会话执行尝试"},
    )

    run_id: Mapped[UUID] = mapped_column(
        ForeignKey("conversation_runs.id", ondelete="RESTRICT"),
        comment="所属执行任务 ID",
    )
    attempt_no: Mapped[int] = mapped_column(
        BigInteger(),
        comment="所属任务内从 1 开始的执行尝试编号",
    )
    start_reason: Mapped[AttemptStartReason] = mapped_column(
        Text(),
        comment="本次尝试的启动原因，首次执行、失败重试或中断恢复",
    )
    status: Mapped[AttemptStatus] = mapped_column(
        Text(),
        comment="本次执行尝试的当前状态",
    )
    resume_checkpoint_id: Mapped[str | None] = mapped_column(
        Text(),
        comment="本次尝试启动时确认的根图恢复来源检查点标识，等待恢复时保持不变",
    )
    lease_token: Mapped[UUID | None] = mapped_column(
        comment="当前执行租约标识，每次重新获取执行权时生成新值",
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="当前执行租约失效时间",
    )
    retry_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="本次尝试结束后计划启动下一次尝试的最早时间",
    )
    error_code: Mapped[str | None] = mapped_column(
        Text(),
        comment="本次尝试失败或中断的业务错误码",
    )
    error_message: Mapped[str | None] = mapped_column(
        Text(),
        comment="本次尝试失败或中断时可安全展示的错误摘要",
    )
    started_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        comment="本次尝试首次开始时间，等待恢复时保持不变",
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="本次尝试完成、失败、取消或确认中断的时间",
    )


class ConversationRunStep(UUIDPrimaryKeyMixin, TimestampMixin, RevisionMixin, Base):
    """保存一次步骤执行的归属、输入、结果和生命周期，重试时新增记录。"""

    __tablename__ = "conversation_run_steps"

    __table_args__ = (
        RevisionMixin.revision_constraint(),
        UniqueConstraint("run_id", "step_no"),
        UniqueConstraint("run_id", "id"),
        # 重试必须属于原任务的同一逻辑操作，也可按前两列查询整个操作的执行历史。
        UniqueConstraint("run_id", "operation_id", "id"),
        ForeignKeyConstraint(
            ["run_id", "attempt_id"],
            ["conversation_run_attempts.run_id", "conversation_run_attempts.id"],
            name="fk_conversation_run_steps_attempt",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["run_id", "parent_step_id"],
            ["conversation_run_steps.run_id", "conversation_run_steps.id"],
            name="fk_conversation_run_steps_parent",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["run_id", "operation_id", "retry_of_step_id"],
            [
                "conversation_run_steps.run_id",
                "conversation_run_steps.operation_id",
                "conversation_run_steps.id",
            ],
            name="fk_conversation_run_steps_retry",
            ondelete="RESTRICT",
        ),
        Index(None, "attempt_id", "step_no"),
        Index(None, "parent_step_id"),
        Index(None, "retry_of_step_id"),
        Index(None, "run_id", "status"),
        CheckConstraint(
            "step_no >= 1 AND step_no = CAST(step_no AS BIGINT)",
            name="step_no_valid",
        ),
        CheckConstraint(
            "parent_step_id IS NULL OR parent_step_id <> id",
            name="parent_step_valid",
        ),
        CheckConstraint(
            "(retry_of_step_id IS NULL AND operation_id = id) OR "
            "(retry_of_step_id IS NOT NULL AND retry_of_step_id <> id AND operation_id <> id)",
            name="operation_valid",
        ),
        CheckConstraint(
            "kind IN ('model_call', 'tool_call', 'approval', 'user_input', 'agent_dispatch', 'context_compaction')",
            name="kind_valid",
        ),
        CheckConstraint(
            "length(trim(name)) > 0",
            name="name_not_blank",
        ),
        CheckConstraint(
            "status IN ('pending', 'running', 'waiting', 'completed', 'failed', 'cancelled', 'skipped', 'interrupted')",
            name="status_valid",
        ),
        CheckConstraint(
            "kind <> 'approval' OR parent_step_id IS NOT NULL",
            name="approval_parent_valid",
        ),
        CheckConstraint(
            "status <> 'waiting' OR kind IN ('approval', 'user_input', 'agent_dispatch')",
            name="waiting_valid",
        ),
        CheckConstraint(
            "tool_call_id IS NULL OR (kind IN ('tool_call', 'user_input', 'agent_dispatch') "
            "AND parent_step_id IS NOT NULL AND length(trim(tool_call_id)) > 0)",
            name="tool_call_valid",
        ),
        CheckConstraint(
            "(status IN ('completed', 'skipped') AND result_data IS NOT NULL) OR "
            "(status NOT IN ('completed', 'skipped') AND result_data IS NULL)",
            name="result_valid",
        ),
        CheckConstraint(
            "usage_data IS NULL OR (kind = 'model_call' AND started_at IS NOT NULL)",
            name="usage_valid",
        ),
        CheckConstraint(
            "(status IN ('failed', 'interrupted') AND error_code IS NOT NULL AND length(trim(error_code)) > 0 "
            "AND error_message IS NOT NULL AND length(trim(error_message)) > 0) OR "
            "(status NOT IN ('failed', 'interrupted') AND error_code IS NULL AND error_message IS NULL)",
            name="error_valid",
        ),
        CheckConstraint(
            "(status = 'pending' AND started_at IS NULL AND finished_at IS NULL) OR "
            "(status IN ('running', 'waiting') AND started_at IS NOT NULL AND finished_at IS NULL) OR "
            "(status IN ('completed', 'interrupted') AND started_at IS NOT NULL AND finished_at IS NOT NULL) OR "
            "(status IN ('failed', 'cancelled', 'skipped') AND finished_at IS NOT NULL)",
            name="lifecycle_valid",
        ),
        CheckConstraint(
            "started_at IS NULL OR finished_at IS NULL OR finished_at >= started_at",
            name="time_order_valid",
        ),
        {"comment": "会话执行步骤"},
    )

    run_id: Mapped[UUID] = mapped_column(
        comment="所属执行任务 ID",
    )
    attempt_id: Mapped[UUID] = mapped_column(
        comment="创建本步骤的执行尝试 ID",
    )
    step_no: Mapped[int] = mapped_column(
        BigInteger(),
        comment="任务内从 1 开始分配的步骤编号，跨执行尝试递增",
    )
    parent_step_id: Mapped[UUID | None] = mapped_column(
        comment="同一任务中直接产生本步骤的父步骤 ID",
    )
    retry_of_step_id: Mapped[UUID | None] = mapped_column(
        comment="本次重试对应的上一次步骤 ID，首次执行为空",
    )
    operation_id: Mapped[UUID] = mapped_column(
        comment="逻辑操作标识，首次执行取本步骤 ID，重试时沿用原值",
    )
    kind: Mapped[StepKind] = mapped_column(
        Text(),
        comment="步骤类型",
    )
    name: Mapped[str] = mapped_column(
        Text(),
        comment="稳定的操作名称，工具调用使用注册的工具名称",
    )
    status: Mapped[StepStatus] = mapped_column(
        Text(),
        comment="当前步骤的执行状态",
    )
    tool_call_id: Mapped[str | None] = mapped_column(
        Text(),
        comment="模型提供的工具调用标识，用于配对工具请求和结果",
    )
    input_data: Mapped[dict[str, object]] = mapped_column(
        JSON(none_as_null=True),
        comment="按步骤类型和版本校验的执行输入",
    )
    result_data: Mapped[dict[str, object] | None] = mapped_column(
        JSON(none_as_null=True),
        comment="步骤完成时的结果或跳过时的原因",
    )
    usage_data: Mapped[dict[str, object] | None] = mapped_column(
        JSON(none_as_null=True),
        comment="模型调用的 Token 用量和统计来源，未知时为空",
    )
    error_code: Mapped[str | None] = mapped_column(
        Text(),
        comment="步骤失败或中断的业务错误码",
    )
    error_message: Mapped[str | None] = mapped_column(
        Text(),
        comment="步骤失败或中断时可安全展示的错误摘要",
    )
    started_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="首次开始执行或等待的时间，恢复时保持不变",
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="步骤完成、失败、取消、跳过或确认中断的时间",
    )
