"""装配各入口共用的启动依赖。"""

from typing import Literal

from app.config.loader import load_settings
from app.config.settings import Settings
from app.runtime.paths import data_dir


class StartupError(Exception):
    """标识启动失败的阶段，底层原因通过异常链保留。"""

    def __init__(self, stage: Literal["data_dir", "config"]) -> None:
        self.stage = stage
        super().__init__(f"应用启动失败（{stage}）")


def load_startup_settings() -> Settings:
    """确定数据目录并加载配置，将已知失败转换为启动异常。"""
    try:
        directory = data_dir()
    except (OSError, ValueError, RuntimeError) as exc:
        raise StartupError("data_dir") from exc

    try:
        return load_settings(directory / "config.toml")
    except (OSError, ValueError) as exc:
        raise StartupError("config") from exc
