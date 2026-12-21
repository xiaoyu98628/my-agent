"""定义凭据来源、存储内容和元信息等共享业务类型。"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
from uuid import UUID


def _check_name(value: str) -> None:
    if not isinstance(value, str) or not value or value != value.strip() or "\x00" in value:
        raise ValueError("名称不能为空或包含首尾空白、空字符")


@dataclass(frozen=True, slots=True)
class EnvReference:
    """保存凭据对应的环境变量名，不读取环境变量的实际值。"""

    env_name: str

    def __post_init__(self) -> None:
        _check_name(self.env_name)

        if "=" in self.env_name:
            raise ValueError("环境变量名不能包含等号")


@dataclass(frozen=True, slots=True)
class EncryptedSecret:
    """保存已加密的凭据及其解密所需的密钥标识和格式版本。"""

    key_id: str
    format_version: int
    sealed_secret: bytes = field(repr=False)

    def __post_init__(self) -> None:
        _check_name(self.key_id)

        if type(self.format_version) is not int or not 1 <= self.format_version <= 2_147_483_647:
            raise ValueError("密文格式版本必须为正的 32 位整数")

        if not isinstance(self.sealed_secret, bytes) or not self.sealed_secret:
            raise ValueError("密文必须为非空 bytes")


type CredentialValue = EnvReference | EncryptedSecret


@dataclass(frozen=True, slots=True)
class CredentialInfo:
    """供配置管理使用的凭据元信息快照，不包含密文。"""

    id: UUID
    kind: str
    source: Literal["env", "encrypted"]
    env_name: str | None
    key_id: str | None
    format_version: int | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class StoredCredential:
    """供凭据解析服务使用的存储数据，包含凭据标识、类型和来源内容。"""

    id: UUID
    kind: str
    value: CredentialValue = field(repr=False)
