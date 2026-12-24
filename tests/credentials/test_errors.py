"""验证凭据异常的统一捕获、诊断消息及接口误用与输入校验的边界。"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid7

import pytest
from pydantic import SecretStr

from app.credentials.cipher import CredentialCipher
from app.credentials.codes import CredentialCode
from app.credentials.errors import (
    CredentialDecryptionError,
    CredentialEnvUnavailableError,
    CredentialError,
    CredentialKeyInvalidError,
    CredentialKeyNotFoundError,
    CredentialKeyringError,
    CredentialValidationError,
)
from app.credentials.key_store import SystemKeyStore
from app.credentials.persistence.repository import CredentialRepository
from app.credentials.service import CredentialService
from app.errors.base import AppError
from app.storage.database import Database
from app.storage.errors import DatabaseError

_ERROR_TYPES = [
    (CredentialError, CredentialCode.NOT_FOUND),
    (CredentialError, CredentialCode.CONFLICT),
    (CredentialError, CredentialCode.IN_USE),
    (CredentialKeyringError, CredentialCode.KEYRING_FAILED),
    (CredentialKeyNotFoundError, CredentialCode.KEY_MISSING),
    (CredentialKeyInvalidError, CredentialCode.KEY_INVALID),
    (CredentialError, CredentialCode.UNSUPPORTED_FORMAT),
    (CredentialError, CredentialCode.ENCRYPTION_FAILED),
    (CredentialDecryptionError, CredentialCode.DECRYPTION_FAILED),
    (CredentialEnvUnavailableError, CredentialCode.ENV_MISSING),
    (CredentialError, CredentialCode.KIND_MISMATCH),
    (CredentialValidationError, CredentialCode.KIND_INVALID),
]


@pytest.mark.parametrize(("error_type", "code"), _ERROR_TYPES)
def test_credential_error_contract(error_type: type[CredentialError], code: CredentialCode) -> None:
    message = "测试用诊断信息"
    with pytest.raises(CredentialError) as caught:
        raise error_type(code, detail=message)

    error = caught.value
    # 允许统一捕获，保留的专用异常之间仍应互相独立。
    assert {cls for cls, _ in _ERROR_TYPES if isinstance(error, cls)} == {CredentialError, error_type}
    assert isinstance(error, AppError)
    assert isinstance(error, RuntimeError)
    assert isinstance(error, ValueError) == (error_type is CredentialValidationError)
    assert not isinstance(error, DatabaseError)
    assert str(error) == message
    assert error.error is code
    assert error.code == code.code
    assert error.kind is code.kind
    assert error.message == code.message
    assert str(error_type(code)) == code.message


async def _assert_type_error(operation: Callable[..., Awaitable[object]], message: str, **kwargs: object) -> None:
    # 动态传参模拟未经过静态检查的调用方，确保错误来自明确的类型检查。
    with pytest.raises(TypeError) as caught:
        await operation(**kwargs)
    assert not isinstance(caught.value, AppError)
    assert str(caught.value) == message


@pytest.mark.asyncio
async def test_cipher_rejects_wrong_argument_types_before_key_access(store: SystemKeyStore) -> None:
    cipher = CredentialCipher(store)
    with patch.object(store, "for_encryption") as get_key:
        await _assert_type_error(
            cipher.encrypt, "凭据标识必须是 UUID", credential_id="private-id", kind="api_key", secret=SecretStr("demo")
        )
        await _assert_type_error(
            cipher.encrypt, "凭据明文必须使用 SecretStr", credential_id=uuid7(), kind="api_key", secret="private-marker"
        )
        get_key.assert_not_called()


@pytest.mark.asyncio
async def test_service_rejects_raw_text_before_encryption_or_transaction(
    database: Database, store: SystemKeyStore
) -> None:
    cipher = CredentialCipher(store)
    service = CredentialService(database, cipher, environment={})
    with patch.object(cipher, "encrypt") as encrypt, patch.object(Database, "transaction") as transaction:
        await _assert_type_error(
            service.create, "凭据来源必须是 EnvReference 或 SecretStr", kind="api_key", source="private-marker"
        )
        await _assert_type_error(
            service.replace_source,
            "凭据来源必须是 EnvReference 或 SecretStr",
            credential_id=uuid7(),
            expected_revision=1,
            source="private-marker",
        )
        encrypt.assert_not_called()
        transaction.assert_not_called()


@pytest.mark.asyncio
async def test_repository_rejects_plaintext_before_sql(database: Database) -> None:
    async with database.transaction() as session:
        repo = CredentialRepository(session)
        with patch.object(session, "execute") as execute:
            await _assert_type_error(
                repo.add,
                "不支持的凭据来源",
                credential_id=uuid7(),
                kind="api_key",
                value=SecretStr("private-marker"),
                now=datetime.now(UTC),
            )
            execute.assert_not_called()
