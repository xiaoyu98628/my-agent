"""定义 stdio 公开方法的请求参数和业务输入转换。"""

from typing import Annotated, Literal
from uuid import UUID

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
)
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.credentials.types import CredentialInput, EnvReference
from app.model_provider.capabilities import ModelCapabilities
from app.model_provider.model_types import ModelInput
from app.model_provider.parameters import ModelParameters
from app.model_provider.provider_types import ProviderInput
from app.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from app.storage.versioning import MAX_REVISION
from app.workspace.types import (
    WorkspaceAction,
    WorkspaceInput,
    WorkspaceView,
)

type EntityId = Annotated[UUID, Field(strict=False)]
type Revision = Annotated[int, Field(ge=1, le=MAX_REVISION)]
type PageSize = Annotated[int, Field(ge=1, le=MAX_PAGE_SIZE)]


class Params(BaseModel):
    """所有请求使用严格字段类型，并拒绝未声明的字段。"""

    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
        allow_inf_nan=False,
    )


class ById(Params):
    """按业务标识查询。"""

    id: EntityId


class Change(ById):
    """携带乐观锁版本的业务操作。"""

    expected_revision: Revision


class Create[T](Params):
    """提交完整的新配置。"""

    config: T


class Update[T](Change):
    """按版本替换完整配置。"""

    config: T


class CursorPage(Params):
    """按业务 ID 游标分页。"""

    after_id: EntityId | None = None
    limit: PageSize = DEFAULT_PAGE_SIZE


class GroupCreate(Params):
    """创建工作区分组。"""

    name: str


class GroupRename(Change):
    """按版本修改分组名称。"""

    name: str


class WorkspaceConfig(Params):
    """工作区公开配置。"""

    name: str
    group_id: EntityId | None = None
    root_path: str | None = None

    additional_paths: list[str] = Field(
        default_factory=list,
        max_length=15,
    )

    def to_input(self) -> WorkspaceInput:
        """转换为不可变的工作区业务输入。"""
        return WorkspaceInput(
            name=self.name,
            group_id=self.group_id,
            root_path=self.root_path,
            additional_paths=tuple(self.additional_paths),
        )


class WorkspaceList(Params):
    """工作区视图、分组和偏移量分页。"""

    view: WorkspaceView = "active"
    group_id: EntityId | None = None
    ungrouped: bool = False

    offset: int = Field(
        default=0,
        ge=0,
        le=MAX_REVISION,
    )

    limit: PageSize = DEFAULT_PAGE_SIZE


class WorkspaceState(Change):
    """修改工作区状态。"""

    action: WorkspaceAction


class EnvSource(Params):
    """保存环境变量引用。"""

    type: Literal["env"]
    env_name: str

    def to_input(self) -> EnvReference:
        """生成环境变量引用，不读取环境变量。"""
        return EnvReference(self.env_name)


class SecretSource(Params):
    """提交需要加密保存的凭据明文。"""

    type: Literal["encrypted"]
    secret: SecretStr = Field(repr=False)

    def to_input(self) -> SecretStr:
        """将敏感字段交给凭据服务。"""
        return self.secret


type Source = Annotated[
    EnvSource | SecretSource,
    Field(discriminator="type"),
]


class CredentialCreate(Params):
    """创建 API Key 类型的凭据。"""

    kind: Literal["api_key"] = "api_key"
    source: Source

    def credential_input(self) -> CredentialInput:
        """转换为凭据服务支持的来源类型。"""
        return self.source.to_input()


class CredentialReplace(Change):
    """按版本替换凭据来源。"""

    source: Source

    def credential_input(self) -> CredentialInput:
        """转换为凭据服务支持的来源类型。"""
        return self.source.to_input()


class ProviderConfig(Params):
    """模型供应商完整配置。"""

    name: str
    base_url: str
    protocol: Literal["chat_completions"] = "chat_completions"
    auth_type: Literal["none", "api_key"] = "api_key"
    credential_id: EntityId | None = None
    enabled: bool = False

    def to_input(self) -> ProviderInput:
        """转换为供应商业务输入。"""
        return ProviderInput(
            name=self.name,
            base_url=self.base_url,
            protocol=self.protocol,
            auth_type=self.auth_type,
            credential_id=self.credential_id,
            enabled=self.enabled,
        )


class ModelConfig(Params):
    """模型完整配置，复用已有能力和调用参数契约。"""

    provider_id: EntityId
    remote_model_id: str
    display_name: str
    enabled: bool

    context_window: int | None = None
    max_output_tokens: int | None = None

    capabilities: ModelCapabilities | None = None
    default_parameters: ModelParameters | None = None

    def to_input(self) -> ModelInput:
        """转换为模型业务输入，保留显式设置的参数。"""
        return ModelInput(
            provider_id=self.provider_id,
            remote_model_id=self.remote_model_id,
            display_name=self.display_name,
            enabled=self.enabled,
            context_window=self.context_window,
            max_output_tokens=self.max_output_tokens,
            capabilities=self.capabilities,
            default_parameters=self.default_parameters,
        )


class ModelList(CursorPage):
    """分页查询模型，可按供应商和启用状态筛选。"""

    provider_id: EntityId | None = None
    selectable_only: bool = False


class ModelEnable(Change):
    """按版本修改模型启用状态。"""

    enabled: bool


class ModelCheck(Params):
    """检查本次模型参数和协议能力。"""

    model_id: EntityId
    streaming: bool = False
    overrides: ModelParameters | None = None


class TextMessage(Params):
    """当前推理接口只允许纯文本消息。"""

    role: Literal["system", "user", "assistant"]
    content: str
    name: str | None = None

    def to_message(self) -> BaseMessage:
        """转换为 LangChain 文本消息。"""
        match self.role:
            case "system":
                return SystemMessage(
                    content=self.content,
                    name=self.name,
                )

            case "user":
                return HumanMessage(
                    content=self.content,
                    name=self.name,
                )

            case "assistant":
                return AIMessage(
                    content=self.content,
                    name=self.name,
                )


class InferenceParams(Params):
    """按模型 ID 执行一次独立的文本推理。"""

    model_id: EntityId

    messages: list[TextMessage] = Field(
        min_length=1,
        max_length=256,
    )

    overrides: ModelParameters | None = None

    def to_messages(self) -> list[BaseMessage]:
        """生成本次调用独占的消息列表。"""
        return [
            message.to_message()
            for message in self.messages
        ]
