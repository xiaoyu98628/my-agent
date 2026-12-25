"""保护分页默认值、上限及整数类型边界。"""

import pytest

from app.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, is_valid_page_size


def test_page_size_contract() -> None:
    assert DEFAULT_PAGE_SIZE == 100
    assert MAX_PAGE_SIZE == 200
    assert all(is_valid_page_size(n) for n in (1, DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE))


@pytest.mark.parametrize("value", [0, -1, 201, True, False, "1", 1.0, None, []])
def test_reject_invalid_page_size(value: object) -> None:
    assert not is_valid_page_size(value)
