"""定义模型能力和调用参数共用的校验规则。"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

type ReasoningEffort = Annotated[str, Field(pattern=r"^[^\s\x00-\x1f\x7f-\x9f]+$")]


class ModelSchema(BaseModel):
    """严格校验模型配置，禁止未知字段和非有限数值。"""

    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
    )


def as_tuple(value: object) -> object:
    """将 JSON 数组转成元组，其他输入交给字段类型校验。"""
    return tuple(value) if isinstance(value, list) else value
