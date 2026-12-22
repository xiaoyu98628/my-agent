"""定义凭据错误码和固定诊断说明，不包含凭据内容或运行环境信息。"""

from app.errors.codes import ErrorCode
from app.errors.kinds import ErrorKind


class CredentialCode(ErrorCode):
    """凭据输入、快照、来源、密钥管理和加解密错误。"""

    NOT_FOUND = (
        "credential.not_found",
        ErrorKind.NOT_FOUND,
        "凭据不存在",
    )

    CONFLICT = (
        "credential.conflict",
        ErrorKind.CONFLICT,
        "凭据已被修改或删除",
    )

    IN_USE = (
        "credential.in_use",
        ErrorKind.CONFLICT,
        "凭据仍被其他配置引用",
    )

    KIND_MISMATCH = (
        "credential.kind_mismatch",
        ErrorKind.FAILED_PRECONDITION,
        "凭据类型与使用要求不匹配",
    )

    ENV_MISSING = (
        "credential.env_missing",
        ErrorKind.FAILED_PRECONDITION,
        "凭据对应的环境变量未设置",
    )

    ENV_EMPTY = (
        "credential.env_empty",
        ErrorKind.FAILED_PRECONDITION,
        "凭据对应的环境变量为空",
    )

    KIND_INVALID = (
        "credential.kind_invalid",
        ErrorKind.INVALID_ARGUMENT,
        "凭据类型无效",
    )

    ENV_NAME_INVALID = (
        "credential.env_name_invalid",
        ErrorKind.INVALID_ARGUMENT,
        "环境变量名无效",
    )

    KEY_NAME_INVALID = (
        "credential.key_name_invalid",
        ErrorKind.INVALID_ARGUMENT,
        "密文记录的密钥标识无效",
    )

    VERSION_INVALID = (
        "credential.version_invalid",
        ErrorKind.INVALID_ARGUMENT,
        "密文格式版本必须为正的 32 位整数",
    )

    SEALED_INVALID = (
        "credential.sealed_invalid",
        ErrorKind.INVALID_ARGUMENT,
        "密文必须为非空 bytes",
    )

    SECRET_EMPTY = (
        "credential.secret_empty",
        ErrorKind.INVALID_ARGUMENT,
        "凭据明文必须是非空字符串",
    )

    SECRET_TOO_LONG = (
        "credential.secret_too_long",
        ErrorKind.INVALID_ARGUMENT,
        "凭据明文过长",
    )

    SECRET_ENCODING = (
        "credential.secret_encoding",
        ErrorKind.INVALID_ARGUMENT,
        "凭据明文无法编码为 UTF-8",
    )

    SNAPSHOT_NAIVE = (
        "credential.snapshot_naive",
        ErrorKind.INVALID_ARGUMENT,
        "凭据快照时间必须带时区",
    )

    SNAPSHOT_RANGE = (
        "credential.snapshot_range",
        ErrorKind.INVALID_ARGUMENT,
        "凭据快照时间超出 UTC 可表示范围",
    )

    UPDATE_TIME_INVALID = (
        "credential.update_time_invalid",
        ErrorKind.INVALID_ARGUMENT,
        "更新时间必须带时区且晚于原时间",
    )

    DATA_DIR_INVALID = (
        "credential.data_dir_invalid",
        ErrorKind.INVALID_ARGUMENT,
        "应用数据目录必须是绝对路径",
    )

    KEYRING_UNSUPPORTED = (
        "credential.keyring_unsupported",
        ErrorKind.UNSUPPORTED,
        "当前平台没有受支持的系统密钥库",
    )

    KEYRING_LOCKED = (
        "credential.keyring_locked",
        ErrorKind.FAILED_PRECONDITION,
        "请解锁系统密钥库",
    )

    KEYRING_FAILED = (
        "credential.keyring_failed",
        ErrorKind.UNAVAILABLE,
        "系统密钥库操作失败",
    )

    INDEX_TIMEOUT = (
        "credential.index_timeout",
        ErrorKind.TIMEOUT,
        "等待主密钥索引锁超时",
    )

    INDEX_PERMISSION = (
        "credential.index_permission",
        ErrorKind.PERMISSION_DENIED,
        "没有权限访问主密钥索引",
    )

    INDEX_IO = (
        "credential.index_io",
        ErrorKind.UNAVAILABLE,
        "无法访问或锁定主密钥索引",
    )

    INDEX_SYMLINK = (
        "credential.index_symlink",
        ErrorKind.FAILED_PRECONDITION,
        "主密钥索引不能是符号链接",
    )

    INDEX_INVALID = (
        "credential.index_invalid",
        ErrorKind.FAILED_PRECONDITION,
        "主密钥索引无效",
    )

    INDEX_CONFLICT = (
        "credential.index_conflict",
        ErrorKind.CONFLICT,
        "主密钥索引与待完成记录冲突",
    )

    KEY_MISSING = (
        "credential.key_missing",
        ErrorKind.FAILED_PRECONDITION,
        "找不到指定的主密钥",
    )

    KEY_INVALID = (
        "credential.key_invalid",
        ErrorKind.FAILED_PRECONDITION,
        "主密钥长度或类型无效",
    )

    KEY_ID_INVALID = (
        "credential.key_id_invalid",
        ErrorKind.FAILED_PRECONDITION,
        "主密钥标识无效",
    )

    KEY_FORMAT = (
        "credential.key_format",
        ErrorKind.FAILED_PRECONDITION,
        "系统密钥库中的主密钥格式无效",
    )

    KEY_MISMATCH = (
        "credential.key_mismatch",
        ErrorKind.FAILED_PRECONDITION,
        "主密钥与标识不匹配",
    )

    KEY_OCCUPIED = (
        "credential.key_occupied",
        ErrorKind.CONFLICT,
        "主密钥标识已被占用",
    )

    KEY_GENERATION = (
        "credential.key_generation",
        ErrorKind.INTERNAL,
        "无法生成主密钥",
    )

    KEY_VERIFY = (
        "credential.key_verify",
        ErrorKind.INTERNAL,
        "主密钥写入校验失败",
    )

    UNSUPPORTED_FORMAT = (
        "credential.unsupported_format",
        ErrorKind.UNSUPPORTED,
        "不支持的凭据密文版本",
    )

    SEALED_LENGTH = (
        "credential.sealed_length",
        ErrorKind.FAILED_PRECONDITION,
        "凭据密文长度无效",
    )

    IDENTITY_INVALID = (
        "credential.identity_invalid",
        ErrorKind.FAILED_PRECONDITION,
        "凭据身份信息无效",
    )

    ENCRYPTION_FAILED = (
        "credential.encryption_failed",
        ErrorKind.INTERNAL,
        "凭据加密失败",
    )

    DECRYPTION_FAILED = (
        "credential.decryption_failed",
        ErrorKind.INTERNAL,
        "凭据解密失败",
    )
