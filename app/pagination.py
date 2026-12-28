"""定义应用服务共用的分页限制。"""

DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 200
MAX_PAGE_OFFSET = 2**63 - 1


def is_valid_page_size(value: object) -> bool:
    """只接受有效范围内的整数，拒绝布尔值和隐式类型转换。"""
    return type(value) is int and 1 <= value <= MAX_PAGE_SIZE
