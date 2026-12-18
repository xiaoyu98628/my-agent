"""定义模型供应商连接和模型配置的数据库映射。"""

from uuid import UUID

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.storage.orm.base import Base
from app.storage.orm.mixins import TimestampMixin, UUIDPrimaryKeyMixin


class Provider(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """保存模型供应商连接配置，凭据由凭据模块单独管理。"""

    __tablename__ = "model_providers"

    __table_args__ = (
        CheckConstraint("length(trim(name)) > 0", name="name_not_blank"),
        CheckConstraint("length(trim(protocol)) > 0", name="protocol_not_blank"),
        CheckConstraint("length(trim(base_url)) > 0", name="base_url_not_blank"),
    )

    name: Mapped[str] = mapped_column(Text())
    protocol: Mapped[str] = mapped_column(Text())
    base_url: Mapped[str] = mapped_column(Text())


class Model(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """保存供应商连接下的模型配置，模型容量未知时为空。"""

    __tablename__ = "models"

    __table_args__ = (
        UniqueConstraint("provider_id", "remote_model_id"),
        CheckConstraint("length(trim(display_name)) > 0", name="display_name_not_blank"),
        CheckConstraint(
            "length(remote_model_id) > 0 AND remote_model_id = trim(remote_model_id)",
            name="remote_model_id_valid",
        ),
        CheckConstraint("context_window > 0", name="context_window_positive"),
        CheckConstraint("max_output_tokens > 0", name="max_output_tokens_positive"),
    )

    provider_id: Mapped[UUID] = mapped_column(
        ForeignKey("model_providers.id", ondelete="RESTRICT"),
    )
    remote_model_id: Mapped[str] = mapped_column(Text())
    display_name: Mapped[str] = mapped_column(Text())
    enabled: Mapped[bool] = mapped_column(
        Boolean(create_constraint=True, name="enabled_boolean"),
    )
    context_window: Mapped[int | None]
    max_output_tokens: Mapped[int | None]
