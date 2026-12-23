"""定义供应商管理对调用方公开的异常。"""

from app.errors.base import AppError
from app.model_provider.codes import ProviderCode


class ProviderError(AppError[ProviderCode], RuntimeError):
    """供应商配置操作失败。"""

    code_type = ProviderCode


class ProviderValidationError(ProviderError, ValueError):
    """供应商配置或操作参数无效。"""
