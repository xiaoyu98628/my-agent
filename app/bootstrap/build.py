"""装配各入口共用的启动依赖。"""

from app.config.loader import load_settings
from app.config.settings import Settings
from app.runtime.paths import data_dir


def load_startup_settings() -> Settings:
    """按当前安装方式确定配置文件并加载配置。"""
    return load_settings(data_dir() / "config.toml")
