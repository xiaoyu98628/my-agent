"""验证凭据密文协议、身份认证、输入边界、密钥选择和异常隔离。"""

import asyncio
from dataclasses import replace
from pathlib import Path
from traceback import format_exception
from unittest.mock import patch
from uuid import UUID, uuid7

import pytest
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr

from app.credentials import cipher, key_store
from app.credentials.cipher import CredentialCipher
from app.credentials.codes import CredentialCode
from app.credentials.errors import (
    CredentialDecryptionError,
    CredentialEncryptionError,
    CredentialKeyInvalidError,
    CredentialKeyNotFoundError,
    CredentialKeyringError,
    CredentialUnsupportedFormatError,
    CredentialValidationError,
)
from app.credentials.key_store import SystemKeyStore
from app.credentials.types import EncryptedSecret, EnvReference, StoredCredential
from tests.credentials.memory_keyring import MemoryKeyring

pytestmark = pytest.mark.asyncio

_ID = UUID("018e9f93-7225-72c2-8f23-243fea90765c")
_KIND = "测试_api"
_TEXT = "  demo-凭据🔑\n"
_LIMIT = 1024 * 1024


async def test_persisted_format_compatibility(store: SystemKeyStore) -> None:
    # 独立按公开布局构造的固定样例，防止加密和解密同时改变编码后仍能通过往返测试。
    expected = EncryptedSecret(
        key_id="630dcd2966c4336691125448bbb25b4ff412a49c732db2c8abc1b8581bd710dd",
        format_version=1,
        sealed_secret=bytes.fromhex(
            "000102030405060708090a0b6722b27ea88aeffe0aec71061f19e7f912dcdac1f5707257d753eec706d08d77e4de"
        ),
    )
    service = CredentialCipher(store)
    with (
        patch.object(key_store, "token_bytes", return_value=bytes(range(32))),
        patch.object(cipher, "token_bytes", return_value=bytes(range(12))) as nonce,
    ):
        actual = await service.encrypt(credential_id=_ID, kind=_KIND, secret=SecretStr(_TEXT))
    nonce.assert_called_once_with(12)
    assert actual == expected
    restored = await service.decrypt(StoredCredential(_ID, _KIND, expected))
    assert isinstance(restored, SecretStr)
    assert restored.get_secret_value() == _TEXT
    assert "demo-" not in repr(restored)


@pytest.mark.parametrize("text", ["x", "🔑" * (_LIMIT // 4)], ids=["one-byte", "max-utf8"])
async def test_plaintext_byte_limits(store: SystemKeyStore, text: str) -> None:
    service = CredentialCipher(store)
    encrypted = await service.encrypt(credential_id=_ID, kind=_KIND, secret=SecretStr(text))
    assert len(encrypted.sealed_secret) == 12 + len(text.encode()) + 16
    restored = await service.decrypt(StoredCredential(_ID, _KIND, encrypted))
    assert restored.get_secret_value() == text


async def test_invalid_input_rejected_before_key_creation(store: SystemKeyStore) -> None:
    service = CredentialCipher(store)
    with patch.object(store, "for_encryption") as get_key:
        for kind in ("", " api", "api ", "api\x00key", "\ud800"):
            with pytest.raises(CredentialValidationError) as caught:
                await service.encrypt(credential_id=_ID, kind=kind, secret=SecretStr(_TEXT))
            assert caught.value.error is CredentialCode.KIND_INVALID
        for text, code in (
            ("", CredentialCode.SECRET_EMPTY),
            ("x" * (_LIMIT + 1), CredentialCode.SECRET_TOO_LONG),
            ("🔑" * (_LIMIT // 4) + "x", CredentialCode.SECRET_TOO_LONG),
            ("private-marker\ud800", CredentialCode.SECRET_ENCODING),
        ):
            with pytest.raises(CredentialValidationError) as caught:
                await service.encrypt(credential_id=_ID, kind=_KIND, secret=SecretStr(text))
            assert caught.value.error is code
            assert isinstance(caught.value, ValueError)
            assert "private-marker" not in "".join(format_exception(caught.value))
        get_key.assert_not_called()


async def test_invalid_records_rejected_before_key_lookup(store: SystemKeyStore) -> None:
    service = CredentialCipher(store)
    value = EncryptedSecret("a" * 64, 1, bytes(29))
    with patch.object(store, "for_decryption") as get_key:
        with pytest.raises(TypeError, match="仅支持解密加密来源的凭据"):
            await service.decrypt(StoredCredential(_ID, _KIND, EnvReference("TEST_TOKEN")))
        with pytest.raises(CredentialUnsupportedFormatError) as failure:
            await service.decrypt(StoredCredential(_ID, _KIND, replace(value, format_version=2)))
        assert failure.value.error is CredentialCode.UNSUPPORTED_FORMAT
        with pytest.raises(CredentialDecryptionError) as failure:
            await service.decrypt(StoredCredential(_ID, "invalid\x00kind", value))
        assert failure.value.error is CredentialCode.IDENTITY_INVALID
        for length in (1, 12, 28, 29 + _LIMIT):
            with pytest.raises(CredentialDecryptionError) as failure:
                await service.decrypt(StoredCredential(_ID, _KIND, replace(value, sealed_secret=bytes(length))))
            assert failure.value.error is CredentialCode.SEALED_LENGTH
        get_key.assert_not_called()


async def test_concurrent_encryption_uses_fresh_nonces(store: SystemKeyStore) -> None:
    service = CredentialCipher(store)
    values = await asyncio.gather(
        *(service.encrypt(credential_id=_ID, kind=_KIND, secret=SecretStr(_TEXT)) for _ in range(8))
    )
    assert len({value.key_id for value in values}) == 1
    assert len({value.sealed_secret[:12] for value in values}) == len(values)
    for value in values:
        assert (await service.decrypt(StoredCredential(_ID, _KIND, value))).get_secret_value() == _TEXT


@pytest.mark.parametrize("index", [0, 12, -1], ids=["nonce", "ciphertext", "tag"])
async def test_modified_envelope_is_rejected(store: SystemKeyStore, index: int) -> None:
    service = CredentialCipher(store)
    value = await service.encrypt(credential_id=_ID, kind=_KIND, secret=SecretStr(_TEXT))
    changed = bytearray(value.sealed_secret)
    changed[index] ^= 1
    with pytest.raises(CredentialDecryptionError):
        await service.decrypt(StoredCredential(_ID, _KIND, replace(value, sealed_secret=bytes(changed))))


async def test_identity_and_key_binding(tmp_path: Path, backend: MemoryKeyring, store: SystemKeyStore) -> None:
    service = CredentialCipher(store)
    value = await service.encrypt(credential_id=_ID, kind=_KIND, secret=SecretStr(_TEXT))
    other_store = SystemKeyStore(tmp_path / "other", backend_factory=lambda: backend)
    other = await other_store.for_encryption()
    for record in (
        StoredCredential(uuid7(), _KIND, value),
        StoredCredential(_ID, "password", value),
        StoredCredential(_ID, _KIND, replace(value, key_id=other.key_id)),
    ):
        with pytest.raises(CredentialDecryptionError):
            await service.decrypt(record)

    # 同一系统用户切换当前密钥后，旧密文仍按记录中的 key_id 解密。
    restored = await CredentialCipher(other_store).decrypt(StoredCredential(_ID, _KIND, value))
    assert restored.get_secret_value() == _TEXT
    assert backend.writes == 2


async def test_authenticated_non_utf8_is_rejected(store: SystemKeyStore) -> None:
    key = await store.for_encryption()
    nonce = bytes(range(12))
    aad = b"my-agent/credentials/v1\x00" + _ID.bytes + _KIND.encode() + b"\x00" + key.key_id.encode("ascii")
    ciphertext = AESGCM(key.material).encrypt(nonce, b"private-marker\xff", aad)
    value = EncryptedSecret(key.key_id, 1, nonce + ciphertext)
    with pytest.raises(CredentialDecryptionError) as caught:
        await CredentialCipher(store).decrypt(StoredCredential(_ID, _KIND, value))
    assert "private-marker" not in "".join(format_exception(caught.value))


async def test_key_errors_keep_their_type(store: SystemKeyStore, backend: MemoryKeyring) -> None:
    service = CredentialCipher(store)
    value = await service.encrypt(credential_id=_ID, kind=_KIND, secret=SecretStr(_TEXT))
    record = StoredCredential(_ID, _KIND, value)
    with patch.object(backend, "get_password", side_effect=OSError):
        with pytest.raises(CredentialKeyringError):
            await service.encrypt(credential_id=_ID, kind=_KIND, secret=SecretStr(_TEXT))
        with pytest.raises(CredentialKeyringError):
            await service.decrypt(record)
    with pytest.raises(CredentialKeyInvalidError):
        await service.decrypt(replace(record, value=replace(value, key_id="bad-key-id")))
    backend.entries.clear()
    with pytest.raises(CredentialKeyNotFoundError):
        await service.decrypt(record)
    assert backend.writes == 1


async def test_crypto_errors_do_not_expose_sensitive_details(store: SystemKeyStore) -> None:
    service = CredentialCipher(store)
    value = await service.encrypt(credential_id=_ID, kind=_KIND, secret=SecretStr(_TEXT))
    marker = "private-marker"
    with (
        patch.object(cipher, "token_bytes", side_effect=OSError(marker)),
        pytest.raises(CredentialEncryptionError) as rng,
    ):
        await service.encrypt(credential_id=_ID, kind=_KIND, secret=SecretStr(_TEXT))
    with patch.object(cipher, "AESGCM", side_effect=UnsupportedAlgorithm(marker)):
        with pytest.raises(CredentialEncryptionError) as encryption:
            await service.encrypt(credential_id=_ID, kind=_KIND, secret=SecretStr(_TEXT))
        with pytest.raises(CredentialDecryptionError) as decryption:
            await service.decrypt(StoredCredential(_ID, _KIND, value))
    assert rng.value.error is CredentialCode.ENCRYPTION_FAILED
    assert encryption.value.error is CredentialCode.ENCRYPTION_FAILED
    assert decryption.value.error is CredentialCode.DECRYPTION_FAILED
    for error in (rng.value, encryption.value, decryption.value):
        assert marker not in "".join(format_exception(error))
