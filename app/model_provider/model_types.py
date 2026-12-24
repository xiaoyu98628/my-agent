"""定义模型配置、分页结果和运行时快照。"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import SecretStr

from app.model_provider.capabilities import ModelCapabilities
from app.model_provider.codes import ModelCode
from app.model_provider.compatibility import ParameterIssue, check_model_parameters
from app.model_provider.errors import ModelValidationError
from app.model_provider.parameters import ModelParameters
from app.model_provider.types import ProviderInfo
from app.storage.versioning import is_valid_revision


def check_id(value: UUID) -> None:
    """在访问数据库前检查模型操作的标识。"""
    if not isinstance(value, UUID):
        raise ModelValidationError(ModelCode.INVALID)


def check_revision(value: int) -> None:
    """将非法版本转换为模型参数错误。"""
    if not is_valid_revision(value):
        raise ModelValidationError(ModelCode.INVALID)


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelInput:
    """完整模型配置，更新时 None 表示清空对应的可选字段。"""

    provider_id: UUID
    remote_model_id: str
    display_name: str
    enabled: bool
    context_window: int | None = None
    max_output_tokens: int | None = None
    capabilities: ModelCapabilities | None = None
    default_parameters: ModelParameters | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.provider_id, UUID) or not isinstance(self.enabled, bool):
            raise ModelValidationError(ModelCode.INVALID)

        for value in (self.remote_model_id, self.display_name):
            if not isinstance(value, str) or not value.strip() or not value.isprintable():
                raise ModelValidationError(ModelCode.INVALID)

        if self.remote_model_id != self.remote_model_id.strip():
            raise ModelValidationError(ModelCode.INVALID)

        # 与现有 PostgreSQL INTEGER 列保持一致，SQLite 使用相同范围。
        for count in (self.context_window, self.max_output_tokens):
            if count is not None and (type(count) is not int or not 1 <= count <= 2_147_483_647):
                raise ModelValidationError(ModelCode.INVALID)

        if self.capabilities is not None and not isinstance(self.capabilities, ModelCapabilities):
            raise ModelValidationError(ModelCode.INVALID)

        if self.default_parameters is not None and not isinstance(self.default_parameters, ModelParameters):
            raise ModelValidationError(ModelCode.INVALID)

        self.resolve_parameters()

    def parameter_issues(self) -> tuple[ParameterIssue, ...]:
        """返回默认参数中仍需适配器确认的项目。"""
        _, issues = self.resolve_parameters()
        return issues

    def resolve_parameters(
        self,
        overrides: ModelParameters | None = None,
    ) -> tuple[ModelParameters | None, tuple[ParameterIssue, ...]]:
        """合并本次覆盖项，拒绝已知冲突，保留能力未知的项目。"""
        parameters = self.default_parameters

        if overrides is not None:
            if not isinstance(overrides, ModelParameters):
                raise ModelValidationError(ModelCode.INVALID)

            parameters = parameters.with_overrides(overrides) if parameters is not None else overrides

        issues = check_model_parameters(
            parameters,
            capabilities=self.capabilities,
            max_output_tokens=self.max_output_tokens,
        )

        conflicts = tuple(issue for issue in issues if issue.is_conflict)

        if conflicts:
            raise ModelValidationError(ModelCode.PARAMETERS, issues=conflicts)

        return parameters, issues


@dataclass(frozen=True, slots=True)
class ModelInfo:
    """模型配置快照，revision 用于条件修改和删除。"""

    id: UUID
    config: ModelInput
    created_at: datetime
    updated_at: datetime
    revision: int


@dataclass(frozen=True, slots=True)
class ModelPage:
    """按模型 ID 升序排列，next_after_id 为空表示没有下一页。"""

    items: tuple[ModelInfo, ...]
    next_after_id: UUID | None


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class PreparedRuntime:
    """合并参数后的配置快照，仅包含凭据引用，供协议适配器做本地校验。"""

    model: ModelInfo
    provider: ProviderInfo
    parameters: ModelParameters | None
    issues: tuple[ParameterIssue, ...]


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class AuthorizedRuntime:
    """单次调用的授权结果，不得记录、缓存或作为协议结果返回。"""

    prepared: PreparedRuntime
    auth: Literal["anonymous"] | SecretStr

    def __post_init__(self) -> None:
        config = self.prepared.provider.config

        if config.auth_type == "none":
            if self.auth != "anonymous":
                raise ModelValidationError(ModelCode.INVALID)
        elif not isinstance(self.auth, SecretStr) or config.credential_id is None:
            raise ModelValidationError(ModelCode.INVALID)
