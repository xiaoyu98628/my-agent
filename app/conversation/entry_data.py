"""定义会话历史条目的内容快照及其读写校验。"""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, model_validator

type EntryKind = Literal[
    "user_message",
    "assistant_message",
    "model_changed",
    "context_compacted",
    "thread_message",
    "agent_task",
]
type ThreadKind = Literal["main", "temporary", "subagent"]
type _Id = Annotated[UUID, Field(strict=False)]

_MEDIA_NAME = r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}"


def _non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("内容不能为空或全为空白")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("文本包含无效的 Unicode 字符") from exc
    return value


def _as_tuple(value: object) -> object:
    return tuple(value) if isinstance(value, list) else value


type _Text = Annotated[str, AfterValidator(_non_blank)]
type _Blocks[T] = Annotated[tuple[T, ...], BeforeValidator(_as_tuple), Field(min_length=1)]


class _Schema(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        allow_inf_nan=False,
        hide_input_in_errors=True,
    )


class _VersionedData(_Schema):
    version: int = Field(ge=1, le=1)


class TextBlock(_Schema):
    """按原样保存文本，包括 Markdown、缩进和换行。"""

    type: Literal["text"]
    text: _Text


class QuoteBlock(_Schema):
    """记录引用原文和在来源文本块中的起始位置。"""

    type: Literal["quote"]
    source_thread_id: _Id
    source_entry_id: _Id
    block_index: int = Field(ge=0)
    start: int = Field(ge=0)
    text: _Text


class AttachmentBlock(_Schema):
    """保存附件标识和展示信息，文件内容由附件存储管理。"""

    type: Literal["image", "file"]
    attachment_id: _Id
    name: _Text
    media_type: Annotated[str, Field(pattern=rf"^{_MEDIA_NAME}/{_MEDIA_NAME}$")]
    size_bytes: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_image(self) -> Self:
        """图片块必须声明图片媒体类型。"""
        if self.type == "image" and not self.media_type.lower().startswith("image/"):
            raise ValueError("图片块的媒体类型必须为 image/*")
        return self


type MessageBlock = Annotated[TextBlock | QuoteBlock | AttachmentBlock, Field(discriminator="type")]
type OutputBlock = Annotated[TextBlock | AttachmentBlock, Field(discriminator="type")]


class UserMessageData(_VersionedData):
    """用户提交的消息，引用只作为补充材料。"""

    blocks: _Blocks[MessageBlock]

    @model_validator(mode="after")
    def validate_content(self) -> Self:
        """要求用户提供正文或附件。"""
        if all(isinstance(block, QuoteBlock) for block in self.blocks):
            raise ValueError("用户消息不能只有引用")
        return self


class AssistantMessageData(_VersionedData):
    """主 Agent 或子 Agent 已提交的可见答复。"""

    blocks: _Blocks[OutputBlock]


class ModelRef(_Schema):
    """保存切换发生时的模型身份与显示名称。"""

    model_id: _Id
    provider_id: _Id
    remote_model_id: _Text
    display_name: _Text

    @model_validator(mode="after")
    def validate_names(self) -> Self:
        """与模型配置保持相同的名称约束。"""
        if not self.remote_model_id.isprintable() or not self.display_name.isprintable():
            raise ValueError("模型标识和名称必须可打印")
        if self.remote_model_id != self.remote_model_id.strip():
            raise ValueError("远端模型标识不能包含首尾空白")
        return self

    @property
    def identity(self) -> tuple[UUID, UUID, str]:
        """比较模型选择时忽略显示名称。"""
        return self.provider_id, self.model_id, self.remote_model_id


class ModelChangedData(_VersionedData):
    """记录切换前后的模型。"""

    previous: ModelRef
    current: ModelRef

    @model_validator(mode="after")
    def validate_change(self) -> Self:
        """单纯改名不产生切换记录。"""
        if self.previous.identity == self.current.identity:
            raise ValueError("切换前后的模型相同")
        return self


class ContextTokenUsage(_Schema):
    """记录相同统计范围内压缩前后的上下文 Token 数量。"""

    before: int = Field(gt=0)
    after: int = Field(ge=0)
    source: Literal["estimated", "measured"]


class ContextCompactedData(_VersionedData):
    """保存会话历史中的上下文压缩提示。"""

    trigger: Literal["manual", "automatic"]
    through_sequence: int = Field(ge=1)
    token_usage: ContextTokenUsage | None = None


class ThreadMessageData(_VersionedData):
    """保存显式投递到接收线程的内容。"""

    sender_kind: ThreadKind
    sender_title: _Text
    blocks: _Blocks[MessageBlock]


class AgentTaskData(_VersionedData):
    """保存子 Agent 本次执行接到的委派任务。"""

    sender_kind: ThreadKind
    sender_title: _Text
    blocks: _Blocks[MessageBlock]

    @model_validator(mode="after")
    def validate_instruction(self) -> Self:
        """委派必须包含明确的任务正文。"""
        if not any(isinstance(block, TextBlock) for block in self.blocks):
            raise ValueError("委派任务必须包含文本指令")
        return self


type EntryData = (
    UserMessageData
    | AssistantMessageData
    | ModelChangedData
    | ContextCompactedData
    | ThreadMessageData
    | AgentTaskData
)

_SCHEMAS: dict[EntryKind, type[EntryData]] = {
    "user_message": UserMessageData,
    "assistant_message": AssistantMessageData,
    "model_changed": ModelChangedData,
    "context_compacted": ContextCompactedData,
    "thread_message": ThreadMessageData,
    "agent_task": AgentTaskData,
}


def validate_entry_data(kind: EntryKind, data: object) -> EntryData:
    """由条目类型决定使用哪个内容模型。"""
    schema = _SCHEMAS.get(kind)
    if schema is None:
        raise ValueError("不支持的会话条目类型")
    return schema.model_validate(data)


def dump_entry_data(kind: EntryKind, data: object) -> dict[str, object]:
    """校验后返回可以直接赋给 SQLAlchemy JSON 列的字典。"""
    return validate_entry_data(kind, data).model_dump(mode="json")


def check_quote_source(quote: QuoteBlock, source: EntryData) -> None:
    """仅在新增引用时，核对已获准读取的来源条目。"""
    if isinstance(source, (ModelChangedData, ContextCompactedData)):
        raise ValueError("来源条目不支持引用")

    if quote.block_index >= len(source.blocks):
        raise ValueError("引用的内容块不存在")

    block = source.blocks[quote.block_index]
    if not isinstance(block, TextBlock) or not block.text.startswith(quote.text, quote.start):
        raise ValueError("引用与原文不一致")
