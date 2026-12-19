"""定义供应商连接、凭据引用和模型配置的数据库映射。"""

from typing import Literal
from uuid import UUID

from sqlalchemy import JSON, Boolean, CheckConstraint, ForeignKey, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.credentials.persistence.models import Credential
from app.storage.orm.base import Base
from app.storage.orm.mixins import TimestampMixin, UUIDPrimaryKeyMixin


class Provider(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """保存供应商连接，停用时允许暂未配置认证凭据。"""

    __tablename__ = "model_providers"

    __table_args__ = (
        UniqueConstraint("credential_id"),
        CheckConstraint("length(trim(name)) > 0", name="name_not_blank"),
        CheckConstraint("length(trim(protocol)) > 0", name="protocol_not_blank"),
        CheckConstraint("length(trim(base_url)) > 0", name="base_url_not_blank"),
        CheckConstraint("auth_type IN ('none', 'bearer', 'x_api_key')", name="auth_type_valid"),
        CheckConstraint("auth_type <> 'none' OR credential_id IS NULL", name="anonymous_without_credential"),
        CheckConstraint(
            "NOT enabled OR auth_type = 'none' OR credential_id IS NOT NULL",
            name="enabled_auth_has_credential",
        ),
    )

    name: Mapped[str] = mapped_column(Text())
    protocol: Mapped[str] = mapped_column(Text())
    base_url: Mapped[str] = mapped_column(Text())
    auth_type: Mapped[Literal["none", "bearer", "x_api_key"]] = mapped_column(Text(), default="none")
    credential_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(Credential.id, ondelete="RESTRICT"),
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean(create_constraint=True, name="enabled_boolean"),
        default=False,
    )


class Model(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """保存连接下的模型规格、能力和默认调用参数。"""

    __tablename__ = "models"

    __table_args__ = (
        UniqueConstraint("provider_id", "remote_model_id"),
        CheckConstraint("length(trim(display_name)) > 0", name="display_name_not_blank"),
        CheckConstraint(
            "length(remote_model_id) > 0 AND remote_model_id = trim(remote_model_id)",
            name="remote_model_id_valid",
        ),
        CheckConstraint(
            "context_window > 0 AND context_window = CAST(context_window AS INTEGER)",
            name="context_window_valid",
        ),
        CheckConstraint(
            "max_output_tokens > 0 AND max_output_tokens = CAST(max_output_tokens AS INTEGER)",
            name="max_output_tokens_valid",
        ),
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

    # 缺失时保存 SQL NULL，更新时整体替换经过校验的对象。
    capabilities: Mapped[dict[str, object] | None] = mapped_column(JSON(none_as_null=True))
    default_parameters: Mapped[dict[str, object] | None] = mapped_column(JSON(none_as_null=True))
