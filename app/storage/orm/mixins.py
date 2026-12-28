"""为 ORM 模型提供可组合的主键、时间和版本字段。"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from app.storage.orm.types import UTCDateTime


class UUIDPrimaryKeyMixin:
    """为使用单列 UUID 主键的模型提供标识字段。"""

    id: Mapped[UUID] = mapped_column(
        Uuid(),
        primary_key=True,
        sort_order=-1,
        comment="主键",
    )


class PinnedAtMixin:
    """记录置顶时间，未置顶时为 None。"""

    pinned_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        nullable=True,
        sort_order=1,
        comment="置顶时间",
    )


class ArchivedAtMixin:
    """记录归档时间，未归档时为 None。"""

    archived_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        nullable=True,
        sort_order=2,
        comment="归档时间",
    )


class CreatedAtMixin:
    """记录创建时间，适用于只追加的记录。"""

    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        sort_order=3,
        comment="创建时间",
    )


class TimestampMixin(CreatedAtMixin):
    """记录创建和最近修改时间，由业务操作显式维护更新时间。"""

    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        sort_order=4,
        comment="更新时间",
    )


class DeletedAtMixin:
    """记录软删除时间，未删除或已恢复时为 None。"""

    deleted_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        nullable=True,
        sort_order=5,
        comment="删除时间",
    )


class RevisionMixin:
    """提供乐观锁版本号，使用方须在 __table_args__ 中声明版本约束。"""

    revision: Mapped[int] = mapped_column(
        BigInteger(),
        nullable=False,
        server_default=text("1"),
        sort_order=6,
        comment="乐观锁版本号",
    )

    @staticmethod
    def revision_constraint() -> CheckConstraint:
        """为每张表创建独立的表级约束，供 Alembic 自动生成建表脚本。"""
        return CheckConstraint(
            "revision >= 1 AND revision = CAST(revision AS BIGINT)",
            name="revision_valid",
        )
