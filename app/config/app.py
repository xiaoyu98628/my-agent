"""定义应用配置。"""

from pydantic import Field

from app.config.base import ConfigModel


class AppSettings(ConfigModel):

    name: str = Field(default="my-agent", min_length=1)
