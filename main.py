"""从源码启动 my-agent 的 stdio 服务。"""

from app.stdio.main import main

if __name__ == "__main__":
    raise SystemExit(main())
