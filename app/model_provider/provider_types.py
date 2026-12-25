"""定义供应商的完整输入、配置快照和分页结果。"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AnyHttpUrl, ValidationError

from app.model_provider.codes import ProviderCode
from app.model_provider.errors import ProviderValidationError
from app.validation import make_revision_check, make_type_check

check_id = make_type_check(
    UUID,
    lambda: ProviderValidationError(
        ProviderCode.INVALID,
    ),
)

check_revision = make_revision_check(
    lambda: ProviderValidationError(
        ProviderCode.INVALID,
    ),
)


def _validate_url(value: str) -> None:
    # 在 URL 解析器规范化输入前排除用户信息、查询串、片段和空白。
    if not isinstance(value, str) or not re.fullmatch(r"https?://[^/@?#\\\s]+(?:/[^?#\\\s]*)?", value):
        raise ProviderValidationError(ProviderCode.URL)

    if not value.isprintable():
        raise ProviderValidationError(ProviderCode.URL)

    try:
        url = AnyHttpUrl(value)
    except ValidationError:
        raise ProviderValidationError(ProviderCode.URL) from None

    if url.port == 0:
        raise ProviderValidationError(ProviderCode.URL)


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderInput:
    """完整连接配置。更新时 credential_id=None 表示解除关联。"""

    name: str
    base_url: str
    protocol: str = "chat_completions"
    auth_type: Literal["none", "api_key"] = "api_key"
    credential_id: UUID | None = None
    enabled: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip() or not self.name.isprintable():
            raise ProviderValidationError(ProviderCode.INVALID)

        if self.protocol != "chat_completions" or not isinstance(self.enabled, bool):
            raise ProviderValidationError(ProviderCode.INVALID)

        _validate_url(self.base_url)

        if self.credential_id is not None and not isinstance(self.credential_id, UUID):
            raise ProviderValidationError(ProviderCode.INVALID)

        if self.auth_type == "none":
            if self.credential_id is not None:
                raise ProviderValidationError(ProviderCode.AUTH)
        elif self.auth_type != "api_key" or (self.enabled and self.credential_id is None):
            raise ProviderValidationError(ProviderCode.AUTH)


@dataclass(frozen=True, slots=True)
class ProviderInfo:
    """供应商快照，revision 用于条件更新和删除。"""

    id: UUID
    config: ProviderInput
    created_at: datetime
    updated_at: datetime
    revision: int


@dataclass(frozen=True, slots=True)
class ProviderPage:
    """按 ID 升序返回，next_after_id 为空表示没有下一页。"""

    items: tuple[ProviderInfo, ...]
    next_after_id: UUID | None
