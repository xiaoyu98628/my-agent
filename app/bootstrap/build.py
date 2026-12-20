"""装配各入口共用的启动依赖。"""

from typing import Literal

from app.config.loader import ensure_config_file
from app.config.settings import Settings
from app.runtime.paths import default_config_file


class StartupError(Exception):
    """标识启动失败的阶段，底层原因通过异常链保留。"""

    def __init__(self, stage: Literal["data_dir", "config"]) -> None:
        self.stage = stage
        super().__init__(f"应用启动失败（{stage}）")


def load_startup_settings() -> Settings:
    """确定数据目录并加载配置，将已知失败转换为启动异常。"""
    try:
        path = default_config_file()
    except (OSError, ValueError, RuntimeError) as exc:
        raise StartupError("data_dir") from exc

    try:
        ensure_config_file(path)
        settings = Settings(config_file=path)

        # 启动时发现 SQLite 路径错误，解析 URL 不会打开数据库。
        _ = settings.database.url
        return settings
    except (OSError, ValueError) as exc:
        raise StartupError("config") from exc
