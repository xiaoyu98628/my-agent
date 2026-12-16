"""定义启动配置模型共用的校验规则。"""

from pydantic import BaseModel, ConfigDict

# 根配置 Settings 继承 BaseSettings，通过展开此字典复用同一组规则。
BASE_MODEL_CONFIG = ConfigDict(
    frozen=True,
    extra="forbid",
    validate_default=True,
    hide_input_in_errors=True,
    allow_inf_nan=False,
)


class ConfigModel(BaseModel):
    """嵌套配置的基类，负责校验传入值，不自行读取配置来源。"""

    model_config = BASE_MODEL_CONFIG
