from app.config.loader import load_settings


def main() -> None:
    settings = load_settings()
    print(f"已加载配置 {settings.config_file}")


if __name__ == "__main__":
    main()