"""定义模型默认调用参数及其覆盖规则，不依赖具体供应商或数据库。"""

from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

type _Effort = Annotated[str, Field(pattern=r"^[^\s\x00-\x1f\x7f-\x9f]+$")]
type _StopSequence = Annotated[str, Field(min_length=1)]


class _ParameterModel(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
    )


class ReasoningParameters(_ParameterModel):
    """通过推理等级或 Token 预算配置推理，第一版每次选择一种方式。"""

    effort: _Effort | None = None
    budget_tokens: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_mode(self) -> Self:
        """拒绝空配置和同时指定两种推理方式的配置。"""
        if (self.effort is None) == (self.budget_tokens is None):
            raise ValueError("effort 和 budget_tokens 必须且只能指定一个")
        return self


class ModelParameters(_ParameterModel):
    """保存第一版生成参数，未提供的字段继承上层配置，显式 None 清除已有值。"""

    version: int = Field(ge=1, le=1)
    temperature: float | None = None
    top_p: float | None = Field(default=None, ge=0, le=1)
    top_k: int | None = Field(default=None, ge=0)
    max_tokens: int | None = Field(default=None, gt=0)
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    seed: int | None = None
    stop: tuple[_StopSequence, ...] | None = None
    reasoning: ReasoningParameters | None = None

    @field_validator("stop", mode="before")
    @classmethod
    def normalize_stop(cls, value: object) -> object:
        """接收 JSON 数组，保留原始空格和换行符。"""
        return tuple(value) if isinstance(value, list) else value

    @field_validator("stop")
    @classmethod
    def validate_stop(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        """按原文比较停止序列，拒绝重复项。"""
        if value is not None and len(value) != len(set(value)):
            raise ValueError("停止序列不能重复")
        return value

    def with_overrides(self, overrides: Self) -> Self:
        """仅覆盖显式提交的字段，推理配置和停止序列整体替换。"""
        values = self.model_dump(exclude_unset=True)
        values.update(overrides.model_dump(exclude_unset=True))
        return type(self).model_validate(values)
