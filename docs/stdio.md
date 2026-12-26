# stdio 通信协议

## 连接限制

- 输入使用 UTF-8 编码，每行一条完整 JSON 消息。
- 输入单行最大 1 MiB，包含换行符。
- 输出单行最大 1 MiB，包含换行符。
- 字符串请求 ID 最长为 128 个字符。
- 请求 ID 支持字符串、整数和显式 null。
- 不接受布尔值作为请求 ID。
- 客户端应优先使用非空字符串请求 ID。
- 请求 ID 在最终响应完成交付前不能复用。
- 默认最大并发请求数为 16。
- 等待交付最终结果的请求仍占用业务容量。
- 等待交付的协议拒绝响应最多为 32 条。
- 单次流式事件累计输出最多为 8 MiB。
- 请求执行超时为 60 秒。
- 正常关闭宽限期为 5 秒。
- POSIX 输出管道单次写入超时为 10 秒。

## 客户端方法

| 方法 | 说明 |
|---|---|
| `system.info` | 返回应用名称 |
| `system.shutdown` | 正常关闭服务 |
| `request.cancel` | 取消指定请求 |
| `workspace.group.create` | 创建工作区分组 |
| `workspace.group.list` | 分页查询工作区分组 |
| `workspace.group.rename` | 修改分组名称 |
| `workspace.group.delete` | 删除分组 |
| `workspace.create` | 创建工作区 |
| `workspace.get` | 查询工作区 |
| `workspace.list` | 分页查询工作区 |
| `workspace.update` | 更新工作区配置 |
| `workspace.change_state` | 修改工作区状态 |
| `credential.create` | 创建凭据 |
| `credential.get` | 查询凭据元信息 |
| `credential.replace_source` | 替换凭据来源 |
| `credential.delete` | 删除凭据 |
| `provider.create` | 创建供应商 |
| `provider.get` | 查询供应商 |
| `provider.list` | 分页查询供应商 |
| `provider.update` | 更新供应商 |
| `provider.delete` | 删除供应商 |
| `model.create` | 创建模型 |
| `model.get` | 查询模型 |
| `model.list` | 分页查询模型 |
| `model.update` | 更新模型 |
| `model.set_enabled` | 修改模型启用状态 |
| `model.delete` | 删除模型 |
| `model.check` | 本地兼容性检查 |
| `inference.invoke` | 非流式文本推理 |
| `inference.stream` | 流式文本推理 |

## 服务端事件

| 方法 | 说明 |
|---|---|
| `inference.delta` | 返回一次模型调用的增量文本或用量 |

## 数据约定

- 业务 ID 使用 UUID 字符串。
- expected_revision 为正整数。
- 配置更新使用完整替换语义。
- 分组、工作区和供应商的 name 以及模型的 display_name 写入时最多 256 个 Unicode 码点。
  历史长名称仍可读取，修改名称或完整替换配置时需满足上限。remote_model_id 不受此上限限制。
- 列表请求返回 -32005 时，保留当前游标或偏移量，减小 limit 后重试。若单条仍超限，停止重试。
- 未指定的模型调用参数继承模型默认值。
- 显式 null 清除对应模型默认参数。
- 凭据查询不返回明文或密文。
- 流式事件按 request_id 隔离。
- sequence 在每个请求内从零开始递增。
- 流式请求以最终响应确定成功或失败。
- token 用量缺失时不进行估算。
- 流式分片用量属于 SDK 归一化结果，不用于费用结算。

## 错误处理

- -32700 表示 JSON 解析失败。
- -32600 表示请求结构无效。
- -32601 表示方法不存在。
- -32602 表示请求参数无效。
- -32603 表示未预期内部错误。
- -32001 表示连接处理容量已满。
- -32002 表示请求已取消。
- -32003 表示请求达到调度超时。
- -32004 表示可公开的业务错误。
- -32005 表示当前响应或流式输出超过协议资源限制。

领域错误通过 error.data.code 和 error.data.kind 提供业务语义。
模型参数冲突通过 error.data.issues 返回具体原因。

## 请求示例

### 查询工作区列表

```json
{"jsonrpc":"2.0","id":1,"method":"workspace.list","params":{"offset":0,"limit":20}}
```

没有工作区时返回：

```json
{"jsonrpc":"2.0","id":1,"result":{"items":[],"next_offset":null}}
```
