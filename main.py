"""从源码目录启动 my-agent。"""

from pathlib import Path

from app.config.loader import load_settings


def main() -> None:
    """以入口文件所在目录作为开发环境的项目根目录。"""
    settings = load_settings(
        project_root=Path(__file__).resolve().parent,
    )

    print(f"已加载配置 {settings.config_file}")


if __name__ == "__main__":
    main()