"""定义凭据模块对调用方公开的异常。"""


class CredentialError(RuntimeError):
    """凭据操作失败。"""


class CredentialNotFoundError(CredentialError):
    """指定的凭据不存在。"""


class CredentialConflictError(CredentialError):
    """更新或删除凭据时，原有快照已失效。"""


class CredentialInUseError(CredentialError):
    """凭据仍被其他配置引用，无法删除。"""


class CredentialKeyringError(CredentialError):
    """无法访问系统密钥库或维护本地密钥索引。"""


class CredentialKeyNotFoundError(CredentialError):
    """指定的主密钥不存在，无法继续使用该密钥。"""


class CredentialKeyInvalidError(CredentialError):
    """密钥标识、密钥内容或写入校验结果无效。"""
