"""定义工作区分组和工作区的数据库映射。"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import JSON, CheckConstraint, ForeignKey, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.storage.orm.base import Base
from app.storage.orm.mixins import DeletedAtMixin, RevisionMixin, TimestampMixin, UUIDPrimaryKeyMixin
from app.storage.orm.types import UTCDateTime


class WorkspaceGroup(UUIDPrimaryKeyMixin, TimestampMixin, RevisionMixin, Base):
    """用于组织工作区的一级分组。"""

    __tablename__ = "workspace_groups"

    __table_args__ = (
        CheckConstraint("length(trim(name)) > 0", name="name_not_blank"),
        {"comment": "工作区分组"},
    )

    name: Mapped[str] = mapped_column(
        Text(),
        comment="分组名称",
    )


class Workspace(UUIDPrimaryKeyMixin, TimestampMixin, DeletedAtMixin, RevisionMixin, Base):
    """工作区的目录配置和生命周期状态。"""

    __tablename__ = "workspaces"

    __table_args__ = (
        UniqueConstraint("root_path"),
        CheckConstraint("length(trim(name)) > 0", name="name_not_blank"),
        CheckConstraint(
            "root_path IS NULL OR length(root_path) > 0",
            name="root_path_not_empty",
        ),
        {"comment": "工作区"},
    )

    group_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("workspace_groups.id", ondelete="SET NULL"),
        index=True,
        comment="所属分组，空表示未分组",
    )

    name: Mapped[str] = mapped_column(
        Text(),
        comment="工作区名称",
    )

    root_path: Mapped[str | None] = mapped_column(
        Text(),
        comment="相对路径的基准目录",
    )

    additional_paths: Mapped[list[str]] = mapped_column(
        JSON(none_as_null=True),
        default=list,
        comment="附加目录的绝对路径列表",
    )

    pinned_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="置顶时间",
    )

    archived_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="归档时间",
    )
