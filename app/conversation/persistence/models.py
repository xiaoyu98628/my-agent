"""定义会话及其历史条目的数据库映射。"""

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
    """保存会话当前配置、历史序号和列表状态。"""

    __tablename__ = "conversations"

    __table_args__ = (
        RevisionMixin.revision_constraint(),
        CheckConstraint("length(trim(title)) > 0", name="title_not_blank"),
        CheckConstraint(
            "title_source IN ('default', 'manual', 'generated')",
            name="title_source_valid",
        ),
        CheckConstraint(
            "last_sequence >= 0 AND last_sequence = CAST(last_sequence AS BIGINT)",
            name="last_sequence_valid",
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
        comment="会话标题",
    )
    title_source: Mapped[Literal["default", "manual", "generated"]] = mapped_column(
        Text(),
        server_default="default",
        comment="标题来源，默认、手动或自动生成",
    )
    model_snapshot: Mapped[dict[str, object]] = mapped_column(
        JSON(none_as_null=True),
        comment="当前选择的模型快照，不包含凭据",
    )
    last_sequence: Mapped[int] = mapped_column(
        BigInteger(),
        server_default=text("0"),
        comment="最后分配的历史条目序号，空会话为 0",
    )
    last_message_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="最后一条有效消息的时间，用于会话列表排序",
    )


class ConversationEntry(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """按会话内的顺序保存用户消息、助手消息和模型切换记录。"""

    __tablename__ = "conversation_entries"

    __table_args__ = (
        UniqueConstraint("conversation_id", "sequence"),
        UniqueConstraint("run_id", "kind"),
        CheckConstraint(
            "sequence >= 1 AND sequence = CAST(sequence AS BIGINT)",
            name="sequence_valid",
        ),
        CheckConstraint(
            "(kind IN ('user_message', 'assistant_message') AND run_id IS NOT NULL) OR "
            "(kind = 'model_changed' AND run_id IS NULL)",
            name="kind_run_valid",
        ),
        {"comment": "会话历史条目"},
    )

    conversation_id: Mapped[UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="RESTRICT"),
        comment="所属会话 ID",
    )
    run_id: Mapped[UUID | None] = mapped_column(
        comment="关联执行 ID，模型切换记录为空",
    )
    sequence: Mapped[int] = mapped_column(
        BigInteger(),
        comment="会话内从 1 开始递增的条目序号",
    )
    kind: Mapped[Literal["user_message", "assistant_message", "model_changed"]] = mapped_column(
        Text(),
        comment="会话历史条目类型",
    )
    data: Mapped[dict[str, object]] = mapped_column(
        JSON(none_as_null=True),
        comment="与条目类型匹配且包含版本号的 JSON 对象",
    )
