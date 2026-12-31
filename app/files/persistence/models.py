"""定义文件对象库、不可变物理文件对象和具名文件的数据库映射。"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    LargeBinary,
    SmallInteger,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.storage.orm.base import Base
from app.storage.orm.checks import dialect_check
from app.storage.orm.mixins import (
    CreatedAtMixin,
    RevisionMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)
from app.storage.orm.types import UTCDateTime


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


class FileObject(UUIDPrimaryKeyMixin, TimestampMixin, RevisionMixin, Base):
    """管理不可变文件内容的存储位置、完整性、操作租约和回收计划。"""

    __tablename__ = "file_objects"

    __table_args__ = (
        RevisionMixin.revision_constraint(),
        UniqueConstraint("storage_key"),
        # 损坏或已进入删除流程的对象不占用相同内容的可用名额。
        Index(
            "uq_file_objects_ready_sha256",
            "sha256",
            unique=True,
            sqlite_where=text("status = 'ready'"),
            postgresql_where=text("status = 'ready'"),
        ),
        Index(None, "status", "lease_expires_at"),
        Index(None, "status", "gc_after"),
        CheckConstraint(
            "length(storage_key) > 0 AND storage_key = trim(storage_key)",
            name="storage_key_valid",
        ),
        CheckConstraint(
            "status IN ('staging', 'ready', 'unavailable', 'deleting')",
            name="status_valid",
        ),
        CheckConstraint(
            "sha256 IS NULL OR length(sha256) = 32",
            name="sha256_length_valid",
        ),
        # SQLite 的 length() 对文本返回字符数，单独校验长度会放过 32 个字符的文本。
        dialect_check(
            "sha256 IS NULL OR typeof(sha256) = 'blob'",
            name="sha256_blob_valid",
            dialect="sqlite",
        ),
        CheckConstraint(
            "size_bytes IS NULL OR (size_bytes >= 0 AND size_bytes = CAST(size_bytes AS BIGINT))",
            name="size_bytes_valid",
        ),
        # 删除任务既可清理未完成的写入，也可回收已有完整内容的对象。
        CheckConstraint(
            "(status IN ('staging', 'deleting') AND sha256 IS NULL AND size_bytes IS NULL) OR "
            "(status IN ('ready', 'unavailable', 'deleting') AND sha256 IS NOT NULL AND size_bytes IS NOT NULL)",
            name="content_valid",
        ),
        CheckConstraint(
            "(lease_token IS NULL AND lease_expires_at IS NULL) OR "
            "(lease_token IS NOT NULL AND lease_expires_at IS NOT NULL AND lease_expires_at > created_at)",
            name="lease_valid",
        ),
        CheckConstraint(
            "(status = 'staging' AND lease_token IS NOT NULL) OR "
            "(status IN ('ready', 'unavailable') AND lease_token IS NULL) OR "
            "status = 'deleting'",
            name="lease_state_valid",
        ),
        # 删除中的对象要么等待首次领取或重试，要么由当前租约持有人处理。
        CheckConstraint(
            "(status = 'staging' AND gc_after IS NULL) OR "
            "status IN ('ready', 'unavailable') OR "
            "(status = 'deleting' AND ("
            "(lease_token IS NULL AND gc_after IS NOT NULL) OR "
            "(lease_token IS NOT NULL AND gc_after IS NULL)))",
            name="gc_valid",
        ),
        CheckConstraint(
            "delete_attempts >= 0 AND delete_attempts = CAST(delete_attempts AS BIGINT)",
            name="delete_attempts_valid",
        ),
        CheckConstraint(
            "(status <> 'deleting' AND delete_attempts = 0) OR "
            "(status = 'deleting' AND (lease_token IS NULL OR delete_attempts >= 1))",
            name="delete_state_valid",
        ),
        CheckConstraint(
            "last_error_code IS NULL OR length(trim(last_error_code)) > 0",
            name="last_error_code_valid",
        ),
        CheckConstraint(
            "(status IN ('staging', 'ready') AND last_error_code IS NULL) OR "
            "(status = 'unavailable' AND last_error_code IS NOT NULL) OR "
            "status = 'deleting'",
            name="error_state_valid",
        ),
        {"comment": "不可变物理文件对象"},
    )

    storage_key: Mapped[str] = mapped_column(
        Text(),
        comment="相对于对象库 objects 目录的唯一存储键，创建后保持不变",
    )
    status: Mapped[Literal["staging", "ready", "unavailable", "deleting"]] = mapped_column(
        Text(),
        comment="物理文件对象的生命周期状态",
    )
    sha256: Mapped[bytes | None] = mapped_column(
        LargeBinary(32),
        comment="完整内容的 SHA-256 二进制摘要，尚未确认时为空",
    )
    size_bytes: Mapped[int | None] = mapped_column(
        BigInteger(),
        comment="完整内容的实际字节数，空文件为 0，尚未确认时为空",
    )
    lease_token: Mapped[UUID | None] = mapped_column(
        Uuid(),
        comment="当前写入或删除操作的租约标识，每次取得操作权时重新生成",
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="当前操作租约的失效时间",
    )
    gc_after: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        comment="最早允许检查回收资格或执行待处理删除的时间",
    )
    delete_attempts: Mapped[int] = mapped_column(
        BigInteger(),
        server_default=text("0"),
        comment="已领取物理删除任务的次数，包含首次领取和重试",
    )
    last_error_code: Mapped[str | None] = mapped_column(
        Text(),
        comment="最近一次对象不可用或删除失败的错误码",
    )


class File(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """保存一份不可变的具名文件，业务归属由引用方维护。"""

    __tablename__ = "files"

    __table_args__ = (
        Index(None, "object_id"),
        CheckConstraint(
            "length(name) > 0 AND name = trim(name) AND name NOT IN ('.', '..')",
            name="name_valid",
        ),
        CheckConstraint(
            "length(media_type) BETWEEN 3 AND 255 AND media_type = lower(trim(media_type)) "
            "AND media_type LIKE '_%/_%' AND media_type NOT LIKE '%/%/%' "
            "AND media_type NOT LIKE '% %' AND media_type NOT LIKE '%;%'",
            name="media_type_valid",
        ),
        {"comment": "不可变的具名文件"},
    )

    object_id: Mapped[UUID] = mapped_column(
        ForeignKey("file_objects.id", ondelete="RESTRICT"),
        comment="文件内容对应的物理对象 ID",
    )
    name: Mapped[str] = mapped_column(
        Text(),
        comment="文件登记时的名称，不含目录",
    )
    media_type: Mapped[str] = mapped_column(
        Text(),
        comment="规范化的小写媒体类型，不含参数",
    )
