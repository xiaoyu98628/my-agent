"""定义配置规则异常。"""

from app.config.codes import ConfigCode
from app.errors.base import AppError


class ConfigError(AppError[ConfigCode], ValueError):
    """同时满足 Pydantic 校验器和现有 ValueError 捕获逻辑。"""

    code_type = ConfigCode
