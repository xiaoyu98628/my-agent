from pathlib import Path

from pydantic import Field

from app.config.base import ConfigModel


class AppSettings(ConfigModel):
    """保存应用启动配置，目录位置由调用方指定。"""

    name: str = Field(default="my-agent", min_length=1)
    data_dir: Path = Path(".my-agent")
