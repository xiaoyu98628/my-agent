"""验证凭据异常的统一捕获、具体类型和诊断消息。"""

import pytest

from app.credentials.errors import (
    CredentialConflictError,
    CredentialDecryptionError,
    CredentialEncryptionError,
    CredentialEnvUnavailableError,
    CredentialError,
    CredentialInUseError,
    CredentialKeyInvalidError,
    CredentialKeyNotFoundError,
    CredentialKeyringError,
    CredentialKindMismatchError,
    CredentialNotFoundError,
    CredentialUnsupportedFormatError,
)
from app.storage.errors import DatabaseError

_ERROR_TYPES = (
    CredentialNotFoundError,
    CredentialConflictError,
    CredentialInUseError,
    CredentialKeyringError,
    CredentialKeyNotFoundError,
    CredentialKeyInvalidError,
    CredentialUnsupportedFormatError,
    CredentialEncryptionError,
    CredentialDecryptionError,
    CredentialEnvUnavailableError,
    CredentialKindMismatchError,
)


@pytest.mark.parametrize("error_type", _ERROR_TYPES)
def test_credential_error_contract(error_type: type[CredentialError]) -> None:
    message = "测试用诊断信息"
    with pytest.raises(CredentialError) as caught:
        raise error_type(message)

    error = caught.value
    # 使用相同的消息，确保各类错误可以独立捕获，不会互相误捕。
    assert [kind for kind in _ERROR_TYPES if isinstance(error, kind)] == [error_type]
    assert isinstance(error, RuntimeError)
    assert not isinstance(error, DatabaseError)
    assert str(error) == message
