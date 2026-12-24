# my-agent

my-agent 是一个基于 Python 的通用任务型 Agent 项目，支持 SQLite 和 PostgreSQL。

## 启动与通信

使用 Python 3.15+ 和 uv。已准备好依赖后，在项目根目录执行以下命令。

```sh
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"system.info"}' | uv run --no-sync my-agent
```

首次启动会创建缺失的默认配置并初始化数据库。源码环境使用项目目录下的
`.my-agent/`，常规安装环境使用用户主目录下的 `.my-agent/`。

应用在迁移完成后检查必需的表和列，发现缺失时停止启动，不自动修补已损坏的结构。

当前 stdio 主要支持 macOS 和 Linux。每行一条 UTF-8 JSON-RPC 消息，
标准输出只写协议消息，诊断写入标准错误。对象内字段名不能重复，包括嵌套参数。

### 当前协议方法

- `system.info` 返回应用名称。
- `request.cancel` 只接受通知，在 `params.id` 中指定要取消的请求。
- `system.shutdown` 停止接收新请求并等待未完成的任务退出。

默认最多同时处理 16 个请求。单个请求到达 60 秒时发出取消请求。
关闭时先等待 5 秒，再请求取消剩余任务。取消采用协作方式，清理仍可能需要时间。

### 内部业务服务

当前已经实现以下内部 Python 服务。

- 工作区与工作区分组管理
- 环境变量凭据与加密凭据管理
- 模型供应商管理
- 模型配置管理
- 文本模型的流式和非流式推理

上述业务服务暂未全部接入 stdio 协议。
携带 API Key 的模型调用要求使用 HTTPS。

## 数据库迁移

在项目根目录执行以下命令。Alembic 使用 `app/storage/alembic.ini`，数据库由应用配置选择。
在源码环境中，默认配置文件是 `.my-agent/config.toml`。缺少配置文件时使用默认 SQLite。

### 常用命令

```bash
# 自动生成迁移
uv run alembic -c app/storage/alembic.ini revision --autogenerate

# 整理迁移脚本的导入
uv run ruff check --select I --fix app/storage/migrations/versions

# 格式化迁移脚本
uv run ruff format app/storage/migrations/versions

# 检查格式化后仍需手动处理的问题
uv run ruff check app/storage/migrations/versions

# 升级数据库
uv run alembic -c app/storage/alembic.ini upgrade head

# 查看迁移历史
uv run alembic -c app/storage/alembic.ini history

# 检查结构差异
uv run alembic -c app/storage/alembic.ini check
```

首次生成建表脚本时，选择一个没有业务表的空数据库。已有迁移历史时，先将开发数据库升级到现有的
`head`，再对比 ORM 变更。使用已有版本部署新数据库时，直接执行 `upgrade head`。

命令行自动生成会按表拆分变更，文件保存在 `app/storage/migrations/versions/`。
同一张表的连续操作会保存在一个版本中。没有差异时不会生成文件。
版本的执行顺序由 `revision` 和 `down_revision` 决定，可通过 `history` 查看。
已有迁移历史时，自动生成迁移应沿用默认的 head，禁止通过 --head base 创建独立版本链。
生成后可用 `uv run alembic -c app/storage/alembic.ini heads` 确认只有一个最新版本。

整理导入和格式化会直接修改版本目录中的脚本。只需处理新文件时，可将命令末尾的目录替换为对应文件路径。
升级前请核对目标数据库，审查每份脚本的 `upgrade()` 和 `downgrade()`，尤其留意删除、重命名和类型转换。
升级后执行 `check`，检查还有哪些 ORM 结构差异可由 Alembic 自动检测。
