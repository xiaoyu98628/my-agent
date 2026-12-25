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
from app.model_provider.provider_types import ProviderInfo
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

    def resolve_parameters(
        self,
        overrides: ModelParameters | None = None,
    ) -> tuple[ModelParameters | None, tuple[ParameterIssue, ...]]:
        """合并本次参数，拒绝已知冲突，并返回能力尚未声明的项目。"""
        parameters = self.default_parameters

        if overrides is not None:
            if not isinstance(overrides, ModelParameters):
                raise ModelValidationError(ModelCode.INVALID)

            if parameters is None:
                parameters = overrides
            else:
                parameters = parameters.with_overrides(overrides)

        issues = check_model_parameters(
            parameters,
            capabilities=self.capabilities,
            max_output_tokens=self.max_output_tokens,
        )

        conflicts = tuple(issue for issue in issues if issue.is_conflict)

        if conflicts:
            raise ModelValidationError(
                ModelCode.PARAMETERS,
                issues=conflicts,
            )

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
    """单次调用准备快照。

    issues 只包含模型未明确声明支持情况的参数。
    该快照不包含授权密钥，不能直接作为协议响应。
    """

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
