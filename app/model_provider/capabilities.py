"""定义模型能力的第一版 JSON 契约，不包含调用偏好或任务权限。"""

from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, model_validator

type Modality = Literal["text", "image", "audio", "video", "file"]
type _Effort = Annotated[str, Field(pattern=r"^[^\s\x00-\x1f\x7f-\x9f]+$")]
type _Probability = Annotated[float, Field(ge=0, le=1)]
type _TopK = Annotated[int, Field(ge=0)]


def _as_tuple(value: object) -> object:
    # ORM 将 JSON 数组读成 list，业务对象使用不可变的 tuple。
    return tuple(value) if isinstance(value, list) else value


def _unique(items: tuple[str, ...]) -> tuple[str, ...]:
    if len(items) != len(set(items)):
        raise ValueError("选项不能重复")
    return items


type _Choices[T: str] = Annotated[tuple[T, ...], BeforeValidator(_as_tuple), AfterValidator(_unique)]
type _Modalities = Annotated[_Choices[Modality], Field(min_length=1)]


class _Capability(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
    )


class ReasoningCapabilities(_Capability):
    """描述推理能力、可选的远端等级标识和预算支持情况。"""

    supported: bool
    efforts: _Choices[_Effort] | None = None
    supports_budget: bool | None = None

    @model_validator(mode="after")
    def validate_reasoning(self) -> Self:
        """不支持推理时不能声明可选等级或预算支持。"""
        if not self.supported and (self.efforts or self.supports_budget):
            raise ValueError("不支持推理时不能配置推理等级或启用预算")
        return self


class ParameterLimits[T: int | float](_Capability):
    """描述一个采样参数的支持状态和已知的闭区间边界。"""

    supported: bool
    min: T | None = None
    max: T | None = None

    @model_validator(mode="after")
    def validate_bounds(self) -> Self:
        """允许仅知道一侧边界，零也可以是有效边界。"""
        if not self.supported and (self.min is not None or self.max is not None):
            raise ValueError("不支持的参数不能配置范围")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("下限不能大于上限")
        return self


class SamplingCapabilities(_Capability):
    """描述模型对各采样参数的支持情况。"""

    temperature: ParameterLimits[float] | None = None
    top_p: ParameterLimits[_Probability] | None = None
    top_k: ParameterLimits[_TopK] | None = None
    frequency_penalty: ParameterLimits[float] | None = None
    presence_penalty: ParameterLimits[float] | None = None
    seed: ParameterLimits[int] | None = None


class ModelCapabilities(_Capability):
    """描述当前连接下模型的已知能力，缺失的可选字段表示未知。"""

    version: int = Field(ge=1, le=1)
    input_modalities: _Modalities | None = None
    output_modalities: _Modalities | None = None
    streaming: bool | None = None
    tool_calling: bool | None = None
    parallel_tool_calling: bool | None = None
    structured_output: bool | None = None
    native_web_search: bool | None = None
    prompt_caching: bool | None = None
    supports_stop: bool | None = None
    reasoning: ReasoningCapabilities | None = None
    sampling: SamplingCapabilities | None = None

    @model_validator(mode="after")
    def validate_tools(self) -> Self:
        """声明并行工具调用前必须明确声明支持工具调用。"""
        if self.parallel_tool_calling is True and self.tool_calling is not True:
            raise ValueError("并行工具调用要求 tool_calling 为 true")
        return self
