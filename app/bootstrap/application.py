"""定义各入口可以使用的应用依赖。"""

from dataclasses import dataclass, field

from app.credentials.service import CredentialService
from app.inference.client import ModelClient
from app.model_provider.model_service import ModelService
from app.model_provider.provider_service import ProviderService
from app.workspace.service import WorkspaceService


@dataclass(frozen=True, slots=True)
class Application:
    """仅在应用上下文内使用，业务组件按需接收其中的依赖。"""

    name: str

    credentials: CredentialService = field(repr=False)
    providers: ProviderService = field(repr=False)
    models: ModelService = field(repr=False)
    inference: ModelClient = field(repr=False)
    workspaces: WorkspaceService = field(repr=False)
