"""定义会话执行任务的类型、状态和等待原因。"""

from typing import Literal

type RunKind = Literal["chat", "agent_task", "context_compaction"]
type RunStatus = Literal["queued", "running", "waiting", "cancelling", "completed", "failed", "cancelled"]
type RunWaitReason = Literal["approval", "user_input", "child_runs", "retry_backoff"]
