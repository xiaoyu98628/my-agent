"""定义各入口可以使用的应用依赖。"""

from dataclasses import dataclass, field

from app.credentials.service import CredentialService


@dataclass(frozen=True, slots=True)
class Application:
    """仅在应用上下文内使用，业务组件按需接收其中的依赖。"""

    name: str
    credentials: CredentialService = field(repr=False)
