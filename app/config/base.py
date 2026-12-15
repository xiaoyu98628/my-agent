from pydantic import BaseModel, ConfigDict


BASE_MODEL_CONFIG = ConfigDict(
    frozen=True,
    extra="forbid",
    validate_default=True,
    hide_input_in_errors=True,
    allow_inf_nan=False,
)

class ConfigModel(BaseModel):
    """统一字段校验和创建后的赋值规则。"""

    model_config = BASE_MODEL_CONFIG