"""定义数据库诊断码，禁止拼入连接信息、SQL 或原始驱动消息。"""

from app.errors.codes import ErrorCode
from app.errors.kinds import ErrorKind


class DatabaseCode(ErrorCode):
    """数据库资源、连接、版本、迁移和事务错误。"""

    SETUP_FAILED = (
        "database.setup_failed",
        ErrorKind.INTERNAL,
        "数据库初始化失败，请检查路径、权限和驱动",
    )

    PERMISSION_DENIED = (
        "database.permission_denied",
        ErrorKind.PERMISSION_DENIED,
        "没有权限访问数据库文件或目录",
    )

    CONNECTION_FAILED = (
        "database.connection_failed",
        ErrorKind.UNAVAILABLE,
        "数据库连接或可用性检查失败",
    )

    DNS_FAILED = (
        "database.dns_failed",
        ErrorKind.UNAVAILABLE,
        "数据库主机名解析失败",
    )

    CONNECTION_REFUSED = (
        "database.connection_refused",
        ErrorKind.UNAVAILABLE,
        "数据库拒绝连接，请检查服务和端口",
    )

    CONNECTION_TIMEOUT = (
        "database.connection_timeout",
        ErrorKind.TIMEOUT,
        "数据库连接或可用性检查超时",
    )

    POOL_TIMEOUT = (
        "database.pool_timeout",
        ErrorKind.TIMEOUT,
        "等待数据库连接池提供连接超时",
    )

    POOL_ERROR = (
        "database.pool_error",
        ErrorKind.INTERNAL,
        "数据库连接池报告异常",
    )

    DISPOSE_FAILED = (
        "database.dispose_failed",
        ErrorKind.INTERNAL,
        "释放数据库连接池失败",
    )

    AUTHENTICATION_FAILED = (
        "database.authentication_failed",
        ErrorKind.FAILED_PRECONDITION,
        "数据库认证失败，请检查账号和认证配置",
    )

    NOT_FOUND = (
        "database.not_found",
        ErrorKind.FAILED_PRECONDITION,
        "目标数据库不存在，请检查数据库名称",
    )

    SQLITE_PATH_MISSING = (
        "database.sqlite_path_missing",
        ErrorKind.FAILED_PRECONDITION,
        "缺少 SQLite 文件路径",
    )

    FOREIGN_KEYS_DISABLED = (
        "database.foreign_keys_disabled",
        ErrorKind.FAILED_PRECONDITION,
        "SQLite 外键约束未启用",
    )

    SCHEMA_CHECK_FAILED = (
        "database.schema_check_failed",
        ErrorKind.UNAVAILABLE,
        "无法核对 PostgreSQL 连接的目标 schema",
    )

    SCHEMA_UNAVAILABLE = (
        "database.schema_unavailable",
        ErrorKind.FAILED_PRECONDITION,
        "PostgreSQL 专用 schema 不可用或连接搜索路径与配置不符",
    )

    MISSING_SCRIPTS = (
        "database.missing_scripts",
        ErrorKind.INTERNAL,
        "应用缺少迁移版本，请检查安装包中的迁移脚本",
    )

    MULTIPLE_HEADS = (
        "database.multiple_script_heads",
        ErrorKind.INTERNAL,
        "应用存在多个迁移头，请检查迁移历史",
    )

    NONLINEAR_HISTORY = (
        "database.nonlinear_history",
        ErrorKind.INTERNAL,
        "应用迁移历史必须为单条线性版本链",
    )

    SCRIPT_LOAD_FAILED = (
        "database.script_load_failed",
        ErrorKind.INTERNAL,
        "无法加载应用的迁移脚本",
    )

    MISSING_REVISION = (
        "database.missing_revision",
        ErrorKind.FAILED_PRECONDITION,
        "数据库没有迁移版本记录，请核对目标数据库和初始化状态",
    )

    REVISION_MISMATCH = (
        "database.revision_mismatch",
        ErrorKind.FAILED_PRECONDITION,
        "数据库迁移版本与应用不匹配，请核对迁移状态",
    )

    MULTIPLE_REVISIONS = (
        "database.multiple_revisions",
        ErrorKind.FAILED_PRECONDITION,
        "数据库记录了多个迁移版本，请核对迁移历史",
    )

    UNKNOWN_REVISION = (
        "database.unknown_revision",
        ErrorKind.FAILED_PRECONDITION,
        "数据库迁移版本与应用不匹配，当前版本不在应用迁移历史中",
    )

    UNSAFE_SCHEMA = (
        "database.unsafe_schema",
        ErrorKind.FAILED_PRECONDITION,
        "PostgreSQL 迁移需要唯一、明确的应用专用 schema",
    )

    UNVERSIONED_OBJECTS = (
        "database.unversioned_objects",
        ErrorKind.FAILED_PRECONDITION,
        "目标库或 schema 已有结构对象但没有迁移版本记录，拒绝自动初始化",
    )

    UNSUPPORTED_DIALECT = (
        "database.unsupported_dialect",
        ErrorKind.UNSUPPORTED,
        "当前数据库不支持迁移",
    )

    MIGRATION_BUSY = (
        "database.migration_busy",
        ErrorKind.CONFLICT,
        "当前进程正在执行另一个数据库迁移",
    )

    MIGRATION_FAILED = (
        "database.migration_failed",
        ErrorKind.INTERNAL,
        "执行数据库迁移脚本失败",
    )

    CLOSED = (
        "database.closed",
        ErrorKind.INTERNAL,
        "数据库资源已关闭",
    )

    OPERATION_FAILED = (
        "database.operation_failed",
        ErrorKind.INTERNAL,
        "数据库操作失败",
    )

    CONSTRAINT_VIOLATION = (
        "database.constraint_violation",
        ErrorKind.CONFLICT,
        "数据库完整性约束冲突",
    )
