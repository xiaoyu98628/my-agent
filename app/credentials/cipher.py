"""使用 AES-256-GCM 保护文本凭据，并认证凭据身份和密钥标识。"""

from secrets import token_bytes
from uuid import UUID

from cryptography.exceptions import (
    InternalError,
    InvalidTag,
    UnsupportedAlgorithm,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr

from app.credentials.codes import CredentialCode
from app.credentials.errors import (
    CredentialDecryptionError,
    CredentialEncryptionError,
    CredentialUnsupportedFormatError,
    CredentialValidationError,
)
from app.credentials.key_store import SystemKeyStore
from app.credentials.types import (
    EncryptedSecret,
    StoredCredential,
    encode_credential_kind,
)

_FORMAT_VERSION = 1
_AAD_PREFIX = f"my-agent/credentials/v{_FORMAT_VERSION}\x00".encode("ascii")

_NONCE_BYTES = 12
_TAG_BYTES = 16

_MAX_SECRET_BYTES = 1024 * 1024

_MIN_SEALED_BYTES = _NONCE_BYTES + 1 + _TAG_BYTES
_MAX_SEALED_BYTES = _NONCE_BYTES + _MAX_SECRET_BYTES + _TAG_BYTES


def _encode_identity(credential_id: UUID, kind: str) -> bytes:
    if not isinstance(credential_id, UUID):
        raise TypeError("凭据标识必须是 UUID")

    return credential_id.bytes + encode_credential_kind(kind)


def _associated_data(identity: bytes, key_id: str) -> bytes:
    # 持久化协议固定为前缀、16 字节 UUID、UTF-8 类型、
    # 空字符和 ASCII 密钥标识。
    return (
        _AAD_PREFIX
        + identity
        + b"\x00"
        + key_id.encode("ascii")
    )


def _encode_secret(secret: SecretStr) -> bytes:
    if not isinstance(secret, SecretStr):
        raise TypeError("凭据明文必须使用 SecretStr")

    text = secret.get_secret_value()

    if not isinstance(text, str) or not text:
        raise CredentialValidationError(
            CredentialCode.SECRET_EMPTY
        )

    # 限制编码前的内存分配，实际存储上限按 UTF-8 字节数计算。
    if len(text) > _MAX_SECRET_BYTES:
        raise CredentialValidationError(
            CredentialCode.SECRET_TOO_LONG
        )

    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        raise CredentialValidationError(
            CredentialCode.SECRET_ENCODING
        ) from None

    if len(data) > _MAX_SECRET_BYTES:
        raise CredentialValidationError(
            CredentialCode.SECRET_TOO_LONG
        )

    return data


def _split_sealed(value: EncryptedSecret) -> tuple[bytes, bytes]:
    if value.format_version != _FORMAT_VERSION:
        raise CredentialUnsupportedFormatError(
            CredentialCode.UNSUPPORTED_FORMAT
        )

    sealed = value.sealed_secret

    if not _MIN_SEALED_BYTES <= len(sealed) <= _MAX_SEALED_BYTES:
        raise CredentialDecryptionError(
            CredentialCode.SEALED_LENGTH
        )

    # AESGCM 接收和返回的密文都包含末尾的认证标签。
    return sealed[:_NONCE_BYTES], sealed[_NONCE_BYTES:]


class CredentialCipher:
    """加解密文本凭据。系统密钥库可能需要用户授权，调用方应在数据库事务外使用。"""

    def __init__(self, key_store: SystemKeyStore) -> None:
        self._key_store = key_store

    async def encrypt(
        self,
        *,
        credential_id: UUID,
        kind: str,
        secret: SecretStr,
    ) -> EncryptedSecret:
        """将明文绑定到指定凭据，保留原始文本及首尾空白。"""
        identity = _encode_identity(credential_id, kind)
        plaintext = _encode_secret(secret)

        key = await self._key_store.for_encryption()
        key_id = key.key_id

        aad = _associated_data(identity, key_id)

        try:
            nonce = token_bytes(_NONCE_BYTES)

            ciphertext = AESGCM(key.material).encrypt(
                nonce,
                plaintext,
                aad,
            )

        except OSError, OverflowError, UnsupportedAlgorithm, InternalError:
            raise CredentialEncryptionError(
                CredentialCode.ENCRYPTION_FAILED
            ) from None

        return EncryptedSecret(
            key_id=key_id,
            format_version=_FORMAT_VERSION,
            sealed_secret=nonce + ciphertext,
        )

    async def decrypt(self, credential: StoredCredential) -> SecretStr:
        """使用记录指定的主密钥解密，认证通过后返回受保护的文本。"""
        value = credential.value

        if not isinstance(value, EncryptedSecret):
            raise TypeError("仅支持解密加密来源的凭据")

        nonce, ciphertext = _split_sealed(value)

        try:
            identity = _encode_identity(
                credential.id,
                credential.kind,
            )
        except TypeError, CredentialValidationError:
            raise CredentialDecryptionError(
                CredentialCode.IDENTITY_INVALID
            ) from None

        # 保留密钥缺失、密钥无效和密钥库不可用各自的异常语义。
        key = await self._key_store.for_decryption(value.key_id)

        aad = _associated_data(identity, value.key_id)

        try:
            plaintext = AESGCM(key.material).decrypt(
                nonce,
                ciphertext,
                aad,
            )

            return SecretStr(plaintext.decode("utf-8"))

        except (
            InvalidTag,
            UnicodeDecodeError,
            OverflowError,
            UnsupportedAlgorithm,
            InternalError,
        ):
            raise CredentialDecryptionError(
                CredentialCode.DECRYPTION_FAILED
            ) from None
