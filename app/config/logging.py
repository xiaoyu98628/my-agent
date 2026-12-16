"""定义应用日志级别。"""

from typing import Literal

from app.config.base import ConfigModel


class LoggingSettings(ConfigModel):
    """控制应用日志的最低输出级别。"""

    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
