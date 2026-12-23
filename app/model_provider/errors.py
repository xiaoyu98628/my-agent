"""定义供应商和模型管理对调用方公开的异常。"""

from app.errors.base import AppError
from app.model_provider.codes import ModelCode, ProviderCode
from app.model_provider.compatibility import ParameterIssue


class ProviderError(AppError[ProviderCode], RuntimeError):
    """供应商配置操作失败。"""

    code_type = ProviderCode


class ProviderValidationError(ProviderError, ValueError):
    """供应商配置或操作参数无效。"""


class ModelError(AppError[ModelCode], RuntimeError):
    """模型配置操作失败。"""

    code_type = ModelCode


class ModelValidationError(ModelError, ValueError):
    """模型输入无效，调用参数冲突时可读取具体字段和原因。"""

    def __init__(
        self,
        error: ModelCode,
        *,
        issues: tuple[ParameterIssue, ...] = (),
    ) -> None:
        super().__init__(error)
        self.issues = issues
