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

## 功能

- 工作区和工作区分组管理
- 环境变量凭据和加密凭据管理
- 模型供应商管理
- 模型配置和生成参数管理
- 模型能力与调用参数检查
- 流式和非流式文本推理
- 并发请求调度、请求取消和超时控制
- SQLite 和 PostgreSQL 自动迁移

## 通信协议

应用通过 stdio 提供 JSON-RPC 2.0 接口。

每行一条 UTF-8 JSON 消息，标准输出只包含协议消息，
诊断日志写入标准错误。

默认最多同时处理 16 个请求。单个请求达到 60 秒时请求取消。
正常关闭时等待 5 秒，之后取消剩余任务并等待资源清理。

模型流式调用通过 inference.delta 通知发送增量文本，
最终响应表示本次请求的完成状态。

管理接口仅供可信本地宿主使用。

接口列表、数据约定与错误处理见 [stdio 通信协议](docs/stdio.md)。

## 数据安全

凭据支持环境变量引用和本地加密保存。

凭据查询接口不返回明文或密文。
携带 API Key 的模型调用要求使用 HTTPS。

不要将真实凭据保存到版本控制文件、示例请求或测试数据中。

## 开发与测试

项目使用 Python 3.15+ 和 uv。

安装开发依赖：

    uv sync --locked --group dev

发行包测试会在离线环境中构建并安装项目，验证安装后的实际运行行为。
当 uv 内置构建后端不满足项目要求时，需要本地缓存中存在符合
`pyproject.toml` 版本要求的 `uv_build`。

如果清理过 uv 缓存并遇到构建依赖缺失错误，可在联网环境下执行
`uv build` 准备构建依赖后重新测试。

执行测试：

    uv run --no-sync python -m pytest -q

代码质量检查：

    uv run --no-sync ruff check app tests main.py
    uv run --no-sync ruff format --check app tests main.py
    uv run --no-sync ty check app tests main.py
    git diff --check

### PostgreSQL 集成测试

默认测试使用临时 SQLite 数据库，依赖 PostgreSQL 的专属测试会自动跳过。

执行 PostgreSQL 集成测试前，需要准备独立的测试数据库。
禁止使用实际业务数据库执行集成测试。

测试数据库用户需要具备以下权限：

- 连接测试数据库。
- 在测试数据库中创建临时表。
- 在测试数据库中创建 schema。
- 访问配置中指定的已有 schema。

在项目根目录下创建 `.my-agent/test-postgresql.toml`，根据实际测试环境填写连接信息。

```toml
[database]
driver = "postgresql"

[database.postgresql]
host = "127.0.0.1"
port = 5432
database = "my_agent_test"
schema_name = "public"
username = "my_agent_test"
password = "your_test_password"
```

`.my-agent/` 已被 Git 忽略，禁止将包含真实凭据的测试配置提交到版本库。

在项目根目录执行完整测试：

```bash
uv run --no-sync python -m pytest -q \
    --orm-postgresql-config=.my-agent/test-postgresql.toml \
    --migration-postgresql-config=.my-agent/test-postgresql.toml \
    tests
```

两个参数可以独立使用：

- `--orm-postgresql-config`：使用 PostgreSQL 执行 ORM 集成测试和部分迁移历史测试，
  通过临时表、临时命名空间和事务回滚隔离测试数据。
- `--migration-postgresql-config`：使用 PostgreSQL 执行应用启动、自动迁移、
  数据库结构检查和迁移并发测试，为相关用例创建独立的随机 schema，
  测试结束后自动清理。

同时指定两个参数即可启用完整的 PostgreSQL 集成测试。
无需提前创建业务表或手动执行 Alembic 迁移。

测试配置仅由上述 pytest 参数指定，不影响应用和 Alembic 使用的默认配置。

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
