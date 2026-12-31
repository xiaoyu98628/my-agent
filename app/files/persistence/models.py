"""定义文件对象库的数据库映射。"""

from typing import Literal
from uuid import UUID

from sqlalchemy import CheckConstraint, SmallInteger, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.storage.orm.base import Base
from app.storage.orm.mixins import RevisionMixin, TimestampMixin


class FileStoreMetadata(TimestampMixin, RevisionMixin, Base):
    """保存当前数据库绑定的对象库身份、存储格式和初始化状态。"""

    __tablename__ = "file_store_metadata"

    __table_args__ = (
        RevisionMixin.revision_constraint(),
        CheckConstraint("slot = 1", name="slot_valid"),
        CheckConstraint(
            "state IN ('unbound', 'initializing', 'ready')",
            name="state_valid",
        ),
        # SQLite 的 INTEGER 列也可能保存小数或文本。
        CheckConstraint(
            "format_version IS NULL OR (format_version >= 1 AND format_version = CAST(format_version AS INTEGER))",
            name="format_version_valid",
        ),
        CheckConstraint(
            "(state = 'unbound' AND store_id IS NULL AND format_version IS NULL) OR "
            "(state IN ('initializing', 'ready') AND store_id IS NOT NULL AND format_version IS NOT NULL)",
            name="binding_valid",
        ),
        {"comment": "文件对象库元数据"},
    )

    slot: Mapped[int] = mapped_column(
        SmallInteger(),
        primary_key=True,
        autoincrement=False,
        sort_order=-1,
        comment="单例主键，固定为 1",
    )
    store_id: Mapped[UUID | None] = mapped_column(
        Uuid(),
        comment="对象库唯一标识，尚未绑定时为空",
    )
    state: Mapped[Literal["unbound", "initializing", "ready"]] = mapped_column(
        Text(),
        comment="对象库初始化状态",
    )
    format_version: Mapped[int | None] = mapped_column(
        comment="对象库物理存储格式版本，尚未绑定时为空",
    )
