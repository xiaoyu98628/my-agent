"""定义会话、历史条目和独立分支快照的数据库映射。"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import JSON, BigInteger, CheckConstraint, ForeignKey, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.storage.orm.base import Base
from app.storage.orm.mixins import (
    ArchivedAtMixin,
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
    """保存会话配置、分支来源、历史序号和列表状态。"""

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
            "last_sequence >= 0 AND last_sequence = CAST(last_sequence AS BIGINT)",
            name="last_sequence_valid",
        ),
        # 父会话永久删除后，保留原分支位置和标题编号。
        CheckConstraint(
            "parent_conversation_id IS NULL OR "
            "(parent_conversation_id <> id AND fork_sequence IS NOT NULL)",
            name="parent_valid",
        ),
        CheckConstraint(
            "fork_sequence IS NULL OR ("
            "fork_sequence BETWEEN 1 AND last_sequence AND "
            "fork_sequence = CAST(fork_sequence AS BIGINT))",
            name="fork_sequence_valid",
        ),
        CheckConstraint(
            "branch_title_number IS NULL OR ("
            "fork_sequence IS NOT NULL AND title_source = 'generated' AND "
            "branch_title_number >= 2 AND "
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
    parent_conversation_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "conversations.id",
            name="fk_conversations_parent_conversation_id_conversations_id",
            ondelete="SET NULL",
        ),
        index=True,
        comment="直接来源会话 ID，原始会话或来源已永久删除时为空",
    )
    fork_sequence: Mapped[int | None] = mapped_column(
        BigInteger(),
        comment="创建分支时复制到的来源条目序号，包含该条目",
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
    model_snapshot: Mapped[dict[str, object]] = mapped_column(
        JSON(none_as_null=True),
        comment="当前选择的模型快照，不包含凭据",
    )
    last_sequence: Mapped[int] = mapped_column(
        BigInteger(),
        server_default=text("0"),
        comment="最后分配的条目序号，空会话为 0，回退时不减小",
    )
    last_message_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="最后一条有效消息的时间，用于会话列表排序",
    )


class ConversationEntry(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """保存本会话的消息和模型切换记录，继承条目拥有独立的内容。"""

    __tablename__ = "conversation_entries"

    __table_args__ = (
        UniqueConstraint("conversation_id", "sequence"),
        UniqueConstraint("run_id", "kind"),
        UniqueConstraint("conversation_id", "source_entry_id"),
        UniqueConstraint("conversation_id", "source_run_id", "kind"),
        CheckConstraint(
            "sequence >= 1 AND sequence = CAST(sequence AS BIGINT)",
            name="sequence_valid",
        ),
        CheckConstraint(
            "source_entry_id IS NULL OR source_entry_id <> id",
            name="source_entry_valid",
        ),
        CheckConstraint(
            "(kind IN ('user_message', 'assistant_message') AND ("
            "    (run_id IS NOT NULL AND source_entry_id IS NULL AND source_run_id IS NULL) OR "
            "    (run_id IS NULL AND source_entry_id IS NOT NULL AND source_run_id IS NOT NULL)"
            ")) OR "
            "(kind = 'model_changed' AND run_id IS NULL AND source_run_id IS NULL)",
            name="kind_run_valid",
        ),
        {"comment": "会话历史条目"},
    )

    conversation_id: Mapped[UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="RESTRICT"),
        comment="所属会话 ID",
    )
    run_id: Mapped[UUID | None] = mapped_column(
        comment="本会话中产生该消息的执行 ID，继承条目和模型切换记录为空",
    )
    source_entry_id: Mapped[UUID | None] = mapped_column(
        comment="继承条目最初的原始条目 ID，本地条目为空",
    )
    source_run_id: Mapped[UUID | None] = mapped_column(
        comment="继承消息最初的原始执行 ID，本地条目和模型切换记录为空",
    )
    sequence: Mapped[int] = mapped_column(
        BigInteger(),
        comment="会话内单调递增的条目序号，允许有效历史中存在间隔",
    )
    kind: Mapped[Literal["user_message", "assistant_message", "model_changed"]] = mapped_column(
        Text(),
        comment="会话历史条目类型",
    )
    data: Mapped[dict[str, object]] = mapped_column(
        JSON(none_as_null=True),
        comment="与条目类型匹配且包含版本号的独立 JSON 内容",
    )
    superseded_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="条目因编辑、重新生成或回退而退出有效历史的时间",
    )
