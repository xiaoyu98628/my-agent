"""定义应用服务共用的分页大小限制。"""

DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 200


def is_valid_page_size(value: object) -> bool:
    """只接受有效范围内的整数，拒绝布尔值和隐式类型转换。"""
    return type(value) is int and 1 <= value <= MAX_PAGE_SIZE
