"""定义公共凭据的数据库映射，支持环境变量引用和本地加密存储。"""

from typing import Literal

from sqlalchemy import CheckConstraint, LargeBinary, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.storage.orm.base import Base
from app.storage.orm.mixins import RevisionMixin, TimestampMixin, UUIDPrimaryKeyMixin


class Credential(UUIDPrimaryKeyMixin, TimestampMixin, RevisionMixin, Base):
    """保存一份凭据的来源和存储信息，密文需要显式查询。"""

    __tablename__ = "credentials"

    __table_args__ = (
        RevisionMixin.revision_constraint(),
        CheckConstraint("length(kind) > 0 AND kind = trim(kind)", name="kind_valid"),
        CheckConstraint(
            "length(env_name) > 0 AND env_name = trim(env_name) AND env_name NOT LIKE '%=%'",
            name="env_name_valid",
        ),
        CheckConstraint("length(key_id) > 0 AND key_id = trim(key_id)", name="key_id_valid"),
        # SQLite 的 INTEGER 列也可能保存小数或文本，额外检查版本号的整数性。
        CheckConstraint(
            "format_version > 0 AND format_version = CAST(format_version AS INTEGER)",
            name="format_version_valid",
        ),
        CheckConstraint("length(sealed_secret) > 0", name="sealed_secret_not_empty"),
        # 每条记录只能采用一种来源，同时明确该来源要求哪些字段存在。
        CheckConstraint(
            "(source = 'env' AND env_name IS NOT NULL "
            "AND key_id IS NULL AND format_version IS NULL AND sealed_secret IS NULL) "
            "OR (source = 'encrypted' AND env_name IS NULL "
            "AND key_id IS NOT NULL AND format_version IS NOT NULL AND sealed_secret IS NOT NULL)",
            name="source_fields",
        ),
        {"comment": "系统凭据的来源与存储信息"},
    )

    kind: Mapped[str] = mapped_column(Text(), comment="凭据类型，如 api_key")
    source: Mapped[Literal["env", "encrypted"]] = mapped_column(
        Text(),
        comment="凭据来源，env 表示引用环境变量，encrypted 表示存储密文",
    )
    env_name: Mapped[str | None] = mapped_column(Text(), comment="存放凭据的环境变量名（仅 env）")
    key_id: Mapped[str | None] = mapped_column(Text(), comment="加密凭据所用的密钥标识（仅 encrypted）")
    format_version: Mapped[int | None] = mapped_column(comment="凭据密文的存储格式版本（仅 encrypted）")
    sealed_secret: Mapped[bytes | None] = mapped_column(
        LargeBinary(),
        deferred=True,
        deferred_raiseload=True,
        comment="凭据密文（仅 encrypted）",
    )
