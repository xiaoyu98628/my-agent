"""验证凭据类型的输入边界和对象表示中的敏感字段隔离。"""

from uuid import uuid7

import pytest

from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialValidationError
from app.credentials.types import EncryptedSecret, EnvReference, StoredCredential


@pytest.mark.parametrize("name", ["", " ", " TOKEN", "TOKEN\t", "A\x00B", "private-marker\ud800"])
def test_invalid_names(name: str) -> None:
    with pytest.raises(CredentialValidationError) as env:
        EnvReference(name)
    assert env.value.error is CredentialCode.ENV_NAME_INVALID
    with pytest.raises(CredentialValidationError) as key:
        EncryptedSecret(name, 1, b"mock")
    assert key.value.error is CredentialCode.KEY_NAME_INVALID
    assert "private-marker" not in str(env.value) + str(key.value)


def test_env_rejects_assignment_without_echoing_value() -> None:
    with pytest.raises(CredentialValidationError) as caught:
        EnvReference("DEMO_TOKEN=private-marker")
    assert caught.value.error is CredentialCode.ENV_NAME_INVALID
    assert "private-marker" not in str(caught.value)


@pytest.mark.parametrize("version", [0, -1, True, 2**31])
def test_invalid_secret_version(version: int) -> None:
    with pytest.raises(CredentialValidationError) as caught:
        EncryptedSecret("test-key", version, b"mock")
    assert caught.value.error is CredentialCode.VERSION_INVALID


def test_empty_ciphertext() -> None:
    with pytest.raises(CredentialValidationError) as caught:
        EncryptedSecret("test-key", 1, b"")
    assert caught.value.error is CredentialCode.SEALED_INVALID


def test_sensitive_fields_are_omitted_from_repr() -> None:
    secret = EncryptedSecret("test-key", 2**31 - 1, b"private-marker")
    assert "private-marker" not in repr(secret)
    assert "sealed_secret" not in repr(secret)
    for value in (secret, EnvReference("TEST_ENV")):
        record = StoredCredential(uuid7(), "api_key", value)
        assert "value=" not in repr(record)
        assert "private-marker" not in repr(record)
