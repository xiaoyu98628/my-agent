"""定义工作区分组和工作区的数据库映射。"""

from uuid import UUID

from sqlalchemy import JSON, CheckConstraint, ForeignKey, Text, UniqueConstraint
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


class WorkspaceGroup(UUIDPrimaryKeyMixin, TimestampMixin, RevisionMixin, Base):
    """用于组织工作区的一级分组。"""

    __tablename__ = "workspace_groups"

    __table_args__ = (
        RevisionMixin.revision_constraint(),
        CheckConstraint("length(trim(name)) > 0", name="name_not_blank"),
        {"comment": "工作区分组"},
    )

    name: Mapped[str] = mapped_column(
        Text(),
        comment="分组名称",
    )


class Workspace(
    UUIDPrimaryKeyMixin,
    PinnedAtMixin,
    ArchivedAtMixin,
    TimestampMixin,
    DeletedAtMixin,
    RevisionMixin,
    Base,
):
    """工作区的目录配置和生命周期状态。"""

    __tablename__ = "workspaces"

    __table_args__ = (
        RevisionMixin.revision_constraint(),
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
