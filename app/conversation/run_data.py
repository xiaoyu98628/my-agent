"""定义执行任务、执行尝试和执行步骤的类型、状态、输入、最终结果和配置快照。"""

from collections.abc import Mapping
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    ValidationInfo,
    field_validator,
    model_validator,
)

from app.conversation.entry_data import ModelRef
from app.model_provider.capabilities import ModelCapabilities
from app.model_provider.compatibility import check_model_parameters
from app.model_provider.model_types import PreparedRuntime
from app.model_provider.parameters import ModelParameters
from app.model_provider.schema import as_tuple
from app.versioning import MAX_REVISION

type RunKind = Literal["chat", "agent_task", "context_compaction"]
type RunStatus = Literal["queued", "running", "waiting", "cancelling", "completed", "failed", "cancelled"]
type RunWaitReason = Literal["approval", "user_input", "child_runs", "retry_backoff"]

type AttemptStartReason = Literal["initial", "retry", "recovery"]
type AttemptStatus = Literal["running", "waiting", "cancelling", "completed", "failed", "cancelled", "interrupted"]

type StepKind = Literal["model_call", "tool_call", "approval", "user_input", "agent_dispatch", "context_compaction"]
type StepStatus = Literal[
    "pending",
    "running",
    "waiting",
    "completed",
    "failed",
    "cancelled",
    "skipped",
    "interrupted",
]

type _Version = Annotated[int, Field(ge=1, le=1)]
type _Sequence = Annotated[int, Field(ge=1, le=2**63 - 1)]
type _Revision = Annotated[int, Field(ge=1, le=MAX_REVISION)]
type _Capacity = Annotated[int, Field(ge=1, le=2**31 - 1)]
type _Key = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.:-]*$")]
type ResultSchemas = Mapping[str, type[BaseModel]]


def _unique(keys: tuple[str, ...]) -> tuple[str, ...]:
    if len(keys) != len(set(keys)):
        raise ValueError("标识不能重复")
    return keys


type _Keys = Annotated[tuple[_Key, ...], BeforeValidator(as_tuple), AfterValidator(_unique)]
type _Omissions = dict[str, Literal[True] | _Omissions]


def _omissions(model: BaseModel) -> _Omissions:
    """只省略未提交的可选空值，重建实例时也保留必填字段。"""
    omitted: _Omissions = {}

    for name, field in type(model).model_fields.items():
        value = getattr(model, name, None)

        if value is None and not field.is_required() and name not in model.model_fields_set:
            omitted[name] = True
        elif isinstance(value, BaseModel) and (nested := _omissions(value)):
            omitted[name] = nested

    return omitted


class _Schema(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        allow_inf_nan=False,
        hide_input_in_errors=True,
    )


class EntryRef(_Schema):
    """引用本次执行所属线程中的一条本地消息。"""

    version: _Version
    entry_sequence: _Sequence


class AgentTaskInput(EntryRef):
    """委派任务的正文位置和可选的结构化返回要求。"""

    result_schema: _Key | None = None


class StructuredOutput(_Schema):
    """为父执行保存按指定契约校验的结果。"""

    schema_key: _Key
    data: dict[str, JsonValue]


class AgentTaskResult(EntryRef):
    """子线程中的最终答复及可选的结构化结果。"""

    structured_output: StructuredOutput | None = None


class CompactionInput(_Schema):
    """提交时允许压缩的历史上界和策略参数。"""

    version: _Version
    history_through_sequence: _Sequence
    target_context_tokens: _Capacity | None = None
    keep_recent_turns: int | None = Field(default=None, ge=0)


class CompactedResult(_Schema):
    """引用已持久化的压缩记录。"""

    version: _Version
    outcome: Literal["compacted"]
    compaction_id: Annotated[UUID, Field(strict=False)]


class SkippedResult(_Schema):
    """已完成检查，但无须生成新摘要。"""

    version: _Version
    outcome: Literal["skipped"]
    reason: Literal["insufficient_history", "already_compacted", "within_budget"]


type CompactionResult = Annotated[CompactedResult | SkippedResult, Field(discriminator="outcome")]


class RunModelSnapshot(ModelRef):
    """冻结本次执行选定的模型和已合并的调用参数。"""

    version: _Version
    model_revision: _Revision
    provider_revision: _Revision
    provider_name: str
    protocol: Literal["chat_completions"]
    context_window: _Capacity | None
    max_output_tokens: _Capacity | None
    capabilities: ModelCapabilities | None
    parameters: ModelParameters | None

    @field_validator("capabilities", "parameters", mode="before")
    @classmethod
    def unpack_config(cls, value: object, info: ValidationInfo) -> object:
        """只展开与字段匹配的配置实例，避免序列化错误回显原值。"""
        if not isinstance(value, (ModelCapabilities, ModelParameters)):
            return value

        expected = ModelCapabilities if info.field_name == "capabilities" else ModelParameters

        if not isinstance(value, expected):
            raise ValueError("模型配置实例与字段类型不匹配")

        try:
            return value.model_dump(
                exclude=_omissions(value),
                warnings="error",
            )
        except ValueError:
            raise ValueError("模型配置实例无法序列化") from None

    @model_validator(mode="after")
    def validate_config(self) -> Self:
        """允许能力未知，拒绝已确认的参数冲突。"""
        if not self.provider_name.strip() or not self.provider_name.isprintable():
            raise ValueError("供应商名称无效")

        issues = check_model_parameters(
            self.parameters,
            capabilities=self.capabilities,
            max_output_tokens=self.max_output_tokens,
        )

        if any(issue.is_conflict for issue in issues):
            raise ValueError("生效参数与模型能力或输出上限冲突")

        return self

    @classmethod
    def from_prepared(cls, prepared: PreparedRuntime) -> Self:
        """只提取允许持久化的字段，不序列化完整连接配置。"""
        model, provider = prepared.model, prepared.provider
        config = model.config

        if config.provider_id != provider.id:
            raise ValueError("模型与供应商不匹配")

        return cls.model_validate(
            {
                "version": 1,
                "model_id": model.id,
                "provider_id": provider.id,
                "remote_model_id": config.remote_model_id,
                "display_name": config.display_name,
                "model_revision": model.revision,
                "provider_revision": provider.revision,
                "provider_name": provider.config.name,
                "protocol": provider.config.protocol,
                "context_window": config.context_window,
                "max_output_tokens": config.max_output_tokens,
                "capabilities": config.capabilities,
                "parameters": prepared.parameters,
            }
        )


class Delegation(_Schema):
    """声明本次任务允许委派的角色范围。"""

    enabled: bool
    allowed_roles: _Keys


class RunLimits(_Schema):
    """本次执行的步骤上限和剩余委派深度。"""

    max_steps: int = Field(gt=0)
    max_delegation_depth: int = Field(ge=0)


class RunAgentSnapshot(_Schema):
    """固定本次执行的角色配置，不携带操作授权。"""

    version: _Version
    role_key: _Key
    role_revision: _Revision
    display_name: str
    instructions: str
    tool_names: _Keys
    delegation: Delegation
    limits: RunLimits

    @model_validator(mode="after")
    def validate_role(self) -> Self:
        """检查角色文本及委派开关、角色范围、剩余深度的一致性。"""
        if not self.display_name.strip() or not self.display_name.isprintable():
            raise ValueError("角色名称无效")

        if not self.instructions.strip():
            raise ValueError("角色指令不能为空")

        self.instructions.encode("utf-8")

        enabled = self.delegation.enabled
        if enabled != bool(self.delegation.allowed_roles) or enabled != (self.limits.max_delegation_depth > 0):
            raise ValueError("委派开关、角色范围和深度不一致")

        return self


class _Run[InputT, ResultT](_Schema):
    status: RunStatus
    input_data: InputT
    result_data: ResultT | None
    model_snapshot: RunModelSnapshot
    agent_snapshot: RunAgentSnapshot

    @model_validator(mode="after")
    def validate_result(self) -> Self:
        """最终结果仅在完成时存在，答复必须晚于输入。"""
        if (self.status == "completed") != (self.result_data is not None):
            raise ValueError("执行状态与最终结果不一致")

        if isinstance(self.input_data, EntryRef) and isinstance(self.result_data, EntryRef):
            if self.result_data.entry_sequence <= self.input_data.entry_sequence:
                raise ValueError("答复序号必须大于输入序号")

        return self


class ChatRunData(_Run[EntryRef, EntryRef]):
    """普通对话的输入和答复。"""

    kind: Literal["chat"]


class AgentTaskRunData(_Run[AgentTaskInput, AgentTaskResult]):
    """子 Agent 的委派输入和执行结果。"""

    kind: Literal["agent_task"]

    @model_validator(mode="after")
    def validate_output(self) -> Self:
        """成功时必须满足委派方声明的返回要求。"""
        if self.result_data is not None:
            output = self.result_data.structured_output
            actual = output.schema_key if output is not None else None

            if actual != self.input_data.result_schema:
                raise ValueError("结构化结果与委派要求不一致")

        return self


class CompactionRunData(_Run[CompactionInput, CompactionResult]):
    """手动压缩使用不带工具和委派能力的专用角色。"""

    kind: Literal["context_compaction"]

    @model_validator(mode="after")
    def validate_compactor(self) -> Self:
        """限制压缩角色的执行范围。"""
        agent = self.agent_snapshot

        if agent.role_key != "context_compactor" or agent.tool_names or agent.delegation.enabled:
            raise ValueError("压缩任务必须使用无工具、禁止委派的压缩角色")

        return self


type RunData = Annotated[ChatRunData | AgentTaskRunData | CompactionRunData, Field(discriminator="kind")]

_ADAPTER = TypeAdapter(RunData, config=ConfigDict(hide_input_in_errors=True))


def validate_run_data(data: object, *, schemas: ResultSchemas | None = None) -> RunData:
    """联合校验 Run 的类型、状态和四个 JSON 列。"""
    run = _ADAPTER.validate_python(data)

    if isinstance(run, AgentTaskRunData) and run.input_data.result_schema is not None:
        schema = schemas.get(run.input_data.result_schema) if schemas is not None else None

        if schema is None:
            raise ValueError("未知的结构化结果契约")

        if run.result_data is not None and run.result_data.structured_output is not None:
            output = run.result_data.structured_output

            try:
                # 字符串可能含有从 JSON 转义解出的孤立代理码点。
                output.model_dump_json(warnings="error")

                schema.model_validate(
                    output.data,
                    strict=True,
                    extra="forbid",
                )
            except ValueError:
                raise ValueError("子 Agent 结构化结果无效") from None

    return run


def dump_run_data(data: object, *, schemas: ResultSchemas | None = None) -> dict[str, object]:
    """写入前重新校验，只返回四个 JSON 列的值。"""
    run = validate_run_data(data, schemas=schemas)

    return run.model_dump(
        mode="json",
        include={"input_data", "result_data", "model_snapshot", "agent_snapshot"},
        exclude=_omissions(run),
    )
