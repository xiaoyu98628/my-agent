"""定义供应商连接、凭据引用和模型配置的数据库映射。"""

from typing import Literal
from uuid import UUID

from sqlalchemy import JSON, Boolean, CheckConstraint, ForeignKey, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.storage.orm.base import Base
from app.storage.orm.mixins import RevisionMixin, TimestampMixin, UUIDPrimaryKeyMixin


class Provider(UUIDPrimaryKeyMixin, TimestampMixin, RevisionMixin, Base):
    """保存供应商连接，停用时允许暂未配置认证凭据。"""

    __tablename__ = "model_providers"

    __table_args__ = (
        RevisionMixin.revision_constraint(),
        UniqueConstraint("credential_id"),
        CheckConstraint("length(trim(name)) > 0", name="name_not_blank"),
        CheckConstraint("length(trim(protocol)) > 0", name="protocol_not_blank"),
        CheckConstraint("length(trim(base_url)) > 0", name="base_url_not_blank"),
        CheckConstraint("auth_type IN ('none', 'api_key')", name="auth_type_valid"),
        CheckConstraint("auth_type <> 'none' OR credential_id IS NULL", name="anonymous_without_credential"),
        CheckConstraint(
            "NOT enabled OR auth_type = 'none' OR credential_id IS NOT NULL",
            name="enabled_auth_has_credential",
        ),
        {"comment": "模型供应商的 API 连接与认证配置"},
    )

    name: Mapped[str] = mapped_column(Text(), comment="供应商连接的显示名称")
    protocol: Mapped[str] = mapped_column(
        Text(),
        comment="调用供应商 API 使用的协议标识，如 chat_completions",
    )
    base_url: Mapped[str] = mapped_column(Text(), comment="供应商 API 的基础 URL")
    auth_type: Mapped[Literal["none", "api_key"]] = mapped_column(
        Text(),
        default="api_key",
        comment="认证方式，none 表示匿名访问，api_key 表示使用 API 密钥",
    )
    credential_id: Mapped[UUID | None] = mapped_column(
        # 显式沿用迁移中的约束名，避免自动命名时提前解析尚未注册的凭据表。
        ForeignKey(
            "credentials.id",
            name="fk_model_providers_credential_id_credentials_id",
            ondelete="RESTRICT",
        ),
        comment="认证凭据 ID，匿名连接须为空，需认证的连接启用时必填",
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean(create_constraint=True, name="enabled_boolean"),
        default=False,
        comment="是否启用该供应商连接",
    )


class Model(UUIDPrimaryKeyMixin, TimestampMixin, RevisionMixin, Base):
    """保存连接下的模型规格、能力和默认调用参数。"""

    __tablename__ = "models"

    __table_args__ = (
        RevisionMixin.revision_constraint(),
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
        {"comment": "供应商连接下的模型规格、能力与默认调用参数"},
    )

    provider_id: Mapped[UUID] = mapped_column(
        ForeignKey("model_providers.id", ondelete="RESTRICT"),
        comment="模型所属的供应商连接 ID",
    )
    remote_model_id: Mapped[str] = mapped_column(
        Text(),
        comment="调用供应商 API 使用的模型标识，在同一连接下唯一",
    )
    display_name: Mapped[str] = mapped_column(Text(), comment="模型在本地显示的名称")
    enabled: Mapped[bool] = mapped_column(
        Boolean(create_constraint=True, name="enabled_boolean"),
        comment="是否启用该模型",
    )
    context_window: Mapped[int | None] = mapped_column(comment="模型上下文窗口大小，单位为 Token，NULL 表示未知")
    max_output_tokens: Mapped[int | None] = mapped_column(comment="模型单次输出的 Token 数上限，NULL 表示未知")

    # 缺失时保存 SQL NULL，更新时整体替换经过校验的对象。
    capabilities: Mapped[dict[str, object] | None] = mapped_column(
        JSON(none_as_null=True),
        comment="模型已知能力（含版本号的 JSON 对象），NULL 表示能力未知",
    )
    default_parameters: Mapped[dict[str, object] | None] = mapped_column(
        JSON(none_as_null=True),
        comment="模型默认调用参数（含版本号的 JSON 对象），NULL 表示未配置",
    )
