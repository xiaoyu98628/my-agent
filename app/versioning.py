"""定义业务记录共用的 BIGINT 乐观锁版本范围。"""

MAX_REVISION = 2**63 - 1


def is_valid_revision(value: object) -> bool:
    """仅接受正整数版本，排除 bool 和需要隐式转换的值。"""
    return type(value) is int and 1 <= value <= MAX_REVISION
