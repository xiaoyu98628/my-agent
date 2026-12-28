"""验证应用错误码的唯一性、异常类型约束和内部详情隔离。"""

import re

import pytest

from app.config.codes import ConfigCode
from app.config.errors import ConfigError
from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialError
from app.errors.base import AppError
from app.errors.kinds import ErrorKind
from app.inference.codes import InferenceCode
from app.inference.errors import InferenceError
from app.model_provider.codes import ModelCode, ProviderCode
from app.model_provider.errors import ModelError, ModelValidationError, ProviderError
from app.runtime.codes import RuntimeCode
from app.runtime.errors import DataDirError, HomeDirectoryError
from app.stdio.codes import RpcCode, StdioCode
from app.stdio.errors import StdioError
from app.storage.codes import DatabaseCode
from app.storage.errors import DatabaseConnectionError, DatabaseError
from app.workspace.codes import WorkspaceCode
from app.workspace.errors import WorkspaceError, WorkspaceValidationError


def test_application_codes_are_unique_and_complete() -> None:
    seen: set[str] = set()
    for enum in (
        RuntimeCode,
        ConfigCode,
        DatabaseCode,
        CredentialCode,
        ProviderCode,
        ModelCode,
        InferenceCode,
        WorkspaceCode,
        StdioCode,
    ):
        # 枚举迭代会跳过别名，同一个错误码不能通过别名重复定义。
        for member in enum.__members__.values():
            assert re.fullmatch(r"[a-z][a-z0-9_]*[.][a-z][a-z0-9_]*", member.code)
            assert member.code not in seen
            assert isinstance(member.kind, ErrorKind)
            assert member.message.strip()
            seen.add(member.code)


@pytest.mark.parametrize(
    ("cls", "parent", "invalid"),
    [
        (ConfigError, ValueError, DatabaseCode.SETUP_FAILED),
        (CredentialError, RuntimeError, DatabaseCode.OPERATION_FAILED),
        (ProviderError, RuntimeError, DatabaseCode.OPERATION_FAILED),
        (InferenceError, RuntimeError, ModelCode.INVALID),
        (ModelError, RuntimeError, ProviderCode.NOT_FOUND),
        (ModelValidationError, ValueError, ProviderCode.INVALID),
        (WorkspaceError, RuntimeError, ModelCode.INVALID),
        (WorkspaceValidationError, ValueError, ProviderCode.INVALID),
        (DatabaseError, RuntimeError, RuntimeCode.HOME),
        (StdioError, Exception, RpcCode.INTERNAL_ERROR),
        (DataDirError, ValueError, ConfigCode.DATA_DIR),
        (HomeDirectoryError, RuntimeError, ConfigCode.MISSING),
    ],
)
def test_module_errors_require_their_own_enum(cls: type[Exception], parent: type[Exception], invalid: object) -> None:
    assert issubclass(cls, parent)
    assert issubclass(cls, AppError)
    for value in (invalid, "private-marker"):
        with pytest.raises(TypeError):
            cls(value)


@pytest.mark.parametrize("detail", ["private-detail", ""])
def test_detail_stays_out_of_diagnostic_message(detail: str) -> None:
    exc = DatabaseConnectionError(DatabaseCode.CONNECTION_FAILED, detail=detail)
    assert exc.code == "database.connection_failed"
    assert exc.kind is ErrorKind.UNAVAILABLE
    assert exc.message == DatabaseCode.CONNECTION_FAILED.message
    assert str(exc) == detail
    assert str(DatabaseConnectionError(exc.error)) == exc.message
