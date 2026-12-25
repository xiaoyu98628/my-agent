"""检查模型已声明的能力、输出上限和生成参数之间的兼容性。"""

from dataclasses import dataclass
from typing import Literal

from app.model_provider.capabilities import (
    ModelCapabilities,
    ParameterLimits,
    ReasoningCapabilities,
    SamplingCapabilities,
)
from app.model_provider.parameters import ModelParameters, ReasoningParameters

type IssueCode = Literal["unknown", "unsupported", "below_min", "above_max", "unsupported_effort"]


@dataclass(frozen=True, slots=True)
class ParameterIssue:
    """模型参数兼容性问题，unknown 表示模型能力尚未声明。"""

    field: str
    code: IssueCode
    limit: int | float | None = None

    @property
    def is_conflict(self) -> bool:
        """已确认的冲突必须拒绝，能力未知允许继续协议校验。"""
        return self.code != "unknown"


def _check_range[T: int | float](
    field: str,
    value: T | None,
    limits: ParameterLimits[T] | None,
) -> ParameterIssue | None:
    if value is None:
        return None
    if limits is None:
        return ParameterIssue(field, "unknown")
    if not limits.supported:
        return ParameterIssue(field, "unsupported")
    if limits.min is not None and value < limits.min:
        return ParameterIssue(field, "below_min", limits.min)
    if limits.max is not None and value > limits.max:
        return ParameterIssue(field, "above_max", limits.max)
    return None


def _check_support(field: str, supported: bool | None) -> ParameterIssue | None:
    if supported is None:
        return ParameterIssue(field, "unknown")
    if not supported:
        return ParameterIssue(field, "unsupported")
    return None


def _check_reasoning(
    value: ReasoningParameters | None,
    capability: ReasoningCapabilities | None,
) -> ParameterIssue | None:
    if value is None:
        return None
    if capability is None:
        return ParameterIssue("reasoning", "unknown")
    if not capability.supported:
        return ParameterIssue("reasoning", "unsupported")

    # ReasoningParameters 已保证等级和预算二选一。
    if value.budget_tokens is not None:
        return _check_support("reasoning.budget_tokens", capability.supports_budget)
    if capability.efforts is None:
        return ParameterIssue("reasoning.effort", "unknown")
    if value.effort not in capability.efforts:
        return ParameterIssue("reasoning.effort", "unsupported_effort")
    return None


def _check_output(requested: int | None, maximum: int | None) -> ParameterIssue | None:
    if requested is None:
        return None
    if maximum is None:
        return ParameterIssue("max_tokens", "unknown")
    if requested > maximum:
        return ParameterIssue("max_tokens", "above_max", maximum)
    return None


def check_model_parameters(
    parameters: ModelParameters | None,
    *,
    capabilities: ModelCapabilities | None,
    max_output_tokens: int | None,
) -> tuple[ParameterIssue, ...]:
    """按固定顺序返回全部问题，不修改参数，也不代表供应商已接受请求。"""
    if parameters is None:
        return ()

    sampling = capabilities.sampling if capabilities is not None else None
    if sampling is None:
        sampling = SamplingCapabilities()

    issues = [
        _check_range("temperature", parameters.temperature, sampling.temperature),
        _check_range("top_p", parameters.top_p, sampling.top_p),
        _check_range("top_k", parameters.top_k, sampling.top_k),
        _check_range("frequency_penalty", parameters.frequency_penalty, sampling.frequency_penalty),
        _check_range("presence_penalty", parameters.presence_penalty, sampling.presence_penalty),
        _check_range("seed", parameters.seed, sampling.seed),
        _check_output(parameters.max_tokens, max_output_tokens),
        _check_reasoning(parameters.reasoning, capabilities.reasoning if capabilities is not None else None),
    ]

    # 空集合表示取消继承的停止序列，调用适配器应省略该参数。
    if parameters.stop:
        supported = capabilities.supports_stop if capabilities is not None else None
        issues.append(_check_support("stop", supported))

    return tuple(issue for issue in issues if issue is not None)
