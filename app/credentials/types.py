"""定义凭据来源、存储内容和元信息等共享业务类型。"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import SecretStr

from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialValidationError
from app.storage.versioning import is_valid_revision


def check_id(value: UUID) -> None:
    """在访问数据库前校验凭据标识。"""
    if not isinstance(value, UUID):
        raise CredentialValidationError(CredentialCode.ID_INVALID)


def check_revision(value: int) -> None:
    """只接受 BIGINT 能表示的正整数，拒绝 bool 和隐式类型转换。"""
    if not is_valid_revision(value):
        raise CredentialValidationError(CredentialCode.REVISION_INVALID)


def _encode_name(value: str, code: CredentialCode) -> bytes:
    if not isinstance(value, str) or not value or value != value.strip() or "\x00" in value:
        raise CredentialValidationError(code)

    try:
        return value.encode("utf-8")
    except UnicodeEncodeError:
        raise CredentialValidationError(code) from None


def encode_credential_kind(kind: str) -> bytes:
    """统一校验两种来源的凭据类型，并返回用于身份认证的字节。"""
    return _encode_name(
        kind,
        CredentialCode.KIND_INVALID,
    )


@dataclass(frozen=True, slots=True)
class EnvReference:
    """保存凭据对应的环境变量名，不读取环境变量的实际值。"""

    env_name: str

    def __post_init__(self) -> None:
        _encode_name(
            self.env_name,
            CredentialCode.ENV_NAME_INVALID,
        )

        if "=" in self.env_name:
            raise CredentialValidationError(CredentialCode.ENV_NAME_INVALID)


def check_encrypted_metadata(
    key_id: str,
    format_version: int,
) -> None:
    """校验无需读取密文即可确认的密钥标识和格式版本。"""
    _encode_name(
        key_id,
        CredentialCode.KEY_NAME_INVALID,
    )

    if type(format_version) is not int or not 1 <= format_version <= 2_147_483_647:
        raise CredentialValidationError(
            CredentialCode.VERSION_INVALID,
        )


@dataclass(frozen=True, slots=True)
class EncryptedSecret:
    """保存已加密的凭据及其解密所需的密钥标识和格式版本。"""

    key_id: str
    format_version: int
    sealed_secret: bytes = field(repr=False)

    def __post_init__(self) -> None:
        check_encrypted_metadata(
            self.key_id,
            self.format_version,
        )

        if not isinstance(self.sealed_secret, bytes) or not self.sealed_secret:
            raise CredentialValidationError(
                CredentialCode.SEALED_INVALID,
            )


type CredentialInput = EnvReference | SecretStr
type CredentialValue = EnvReference | EncryptedSecret


@dataclass(frozen=True, slots=True)
class CredentialInfo:
    """不含密文的凭据快照，修改和删除时使用 revision 校验版本。"""

    id: UUID
    kind: str
    source: Literal["env", "encrypted"]
    env_name: str | None
    key_id: str | None
    format_version: int | None
    created_at: datetime
    updated_at: datetime
    revision: int


@dataclass(frozen=True, slots=True)
class StoredCredential:
    """供凭据解析服务使用的存储数据，包含凭据标识、类型和来源内容。"""

    id: UUID
    kind: str
    value: CredentialValue = field(repr=False)
