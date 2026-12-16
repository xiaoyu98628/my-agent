"""从源码目录启动 my-agent。"""

import sys
from pathlib import Path

from app.config.loader import load_settings


def main() -> None:
    """使用源码入口所在目录定位开发配置。"""
    project_root = Path(__file__).resolve().parent
    settings = load_settings(project_root=project_root)

    print(f"已加载配置 {settings.config_file}", file=sys.stderr)


if __name__ == "__main__":
    main()