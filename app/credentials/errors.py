"""定义凭据模块对调用方公开的异常。"""

from app.credentials.codes import CredentialCode
from app.errors.base import AppError


class CredentialError(AppError[CredentialCode], RuntimeError):
    """凭据操作失败。"""

    code_type = CredentialCode


class CredentialValidationError(CredentialError, ValueError):
    """凭据输入或快照参数不合法，兼容原有 ValueError 捕获。"""


class CredentialKeyringError(CredentialError):
    """无法访问系统密钥库、生成主密钥或维护本地密钥索引。"""


class CredentialKeyNotFoundError(CredentialError):
    """指定的主密钥不存在，无法继续使用该密钥。"""


class CredentialKeyInvalidError(CredentialError):
    """密钥标识、密钥内容或写入校验结果无效。"""


class CredentialDecryptionError(CredentialError):
    """密文无效、认证失败或无法还原凭据。"""


class CredentialEnvUnavailableError(CredentialError):
    """引用的环境变量未配置、不可用或值为空。"""
