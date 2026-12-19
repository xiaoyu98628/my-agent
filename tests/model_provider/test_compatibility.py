"""验证合并后的生成参数与模型能力、输出上限的组合校验及问题分类。"""

import pytest

from app.model_provider.capabilities import ModelCapabilities
from app.model_provider.compatibility import IssueCode, ParameterIssue, check_model_parameters
from app.model_provider.parameters import ModelParameters


@pytest.mark.parametrize(
    "parameters",
    [
        None,
        ModelParameters(version=1),
        ModelParameters(version=1, temperature=None, reasoning=None, stop=None, max_tokens=None),
    ],
)
def test_missing_or_cleared_parameters_need_no_capability(parameters: ModelParameters | None) -> None:
    assert check_model_parameters(parameters, capabilities=None, max_output_tokens=None) == ()


@pytest.mark.parametrize("field", ["temperature", "top_p", "top_k", "frequency_penalty", "presence_penalty", "seed"])
@pytest.mark.parametrize(
    ("value", "limits", "expected"),
    [
        (0, None, ("unknown", None)),
        (0, {"supported": False}, ("unsupported", None)),
        (0, {"supported": True}, None),
        (0, {"supported": True, "min": 0, "max": 0}, None),
        (1, {"supported": True, "min": 0, "max": 1}, None),
        (0, {"supported": True, "min": 1}, ("below_min", 1)),
        (1, {"supported": True, "max": 0}, ("above_max", 0)),
    ],
)
def test_numeric_parameter_support_and_closed_bounds(
    field: str, value: int, limits: dict[str, object] | None, expected: tuple[IssueCode, int | None] | None
) -> None:
    params = ModelParameters.model_validate({"version": 1, field: value})
    caps = ModelCapabilities.model_validate({"version": 1, "sampling": {field: limits}})
    issues = check_model_parameters(params, capabilities=caps, max_output_tokens=None)
    assert issues == (() if expected is None else (ParameterIssue(field, *expected),))


@pytest.mark.parametrize(
    ("maximum", "expected"),
    [
        (None, (ParameterIssue("max_tokens", "unknown"),)),
        (511, (ParameterIssue("max_tokens", "above_max", 511),)),
        (512, ()),
        (513, ()),
    ],
)
def test_output_limit_is_independent_of_capabilities(maximum: int | None, expected: tuple[ParameterIssue, ...]) -> None:
    params = ModelParameters(version=1, max_tokens=512)
    assert check_model_parameters(params, capabilities=None, max_output_tokens=maximum) == expected


@pytest.mark.parametrize(
    ("request_data", "capability", "expected"),
    [
        ({"effort": "high"}, None, (ParameterIssue("reasoning", "unknown"),)),
        ({"budget_tokens": 1}, {"supported": False}, (ParameterIssue("reasoning", "unsupported"),)),
        ({"effort": "high"}, {"supported": True}, (ParameterIssue("reasoning.effort", "unknown"),)),
        (
            {"effort": "high"},
            {"supported": True, "efforts": []},
            (ParameterIssue("reasoning.effort", "unsupported_effort"),),
        ),
        (
            {"effort": "HIGH"},
            {"supported": True, "efforts": ["high"]},
            (ParameterIssue("reasoning.effort", "unsupported_effort"),),
        ),
        ({"effort": "high"}, {"supported": True, "efforts": ["low", "high"], "supports_budget": False}, ()),
        ({"budget_tokens": 1}, {"supported": True}, (ParameterIssue("reasoning.budget_tokens", "unknown"),)),
        (
            {"budget_tokens": 1},
            {"supported": True, "supports_budget": False},
            (ParameterIssue("reasoning.budget_tokens", "unsupported"),),
        ),
        ({"budget_tokens": 1}, {"supported": True, "efforts": [], "supports_budget": True}, ()),
    ],
)
def test_reasoning_checks_only_the_selected_mode(
    request_data: dict[str, object], capability: dict[str, object] | None, expected: tuple[ParameterIssue, ...]
) -> None:
    params = ModelParameters.model_validate({"version": 1, "reasoning": request_data})
    caps = ModelCapabilities.model_validate({"version": 1, "reasoning": capability})
    assert check_model_parameters(params, capabilities=caps, max_output_tokens=None) == expected


@pytest.mark.parametrize(
    ("stop", "supported", "expected"),
    [
        ((), False, ()),
        ((), None, ()),
        (("\n",), None, (ParameterIssue("stop", "unknown"),)),
        ((" ",), False, (ParameterIssue("stop", "unsupported"),)),
        (("END",), True, ()),
    ],
)
def test_only_nonempty_stop_sequences_require_support(
    stop: tuple[str, ...], supported: bool | None, expected: tuple[ParameterIssue, ...]
) -> None:
    params = ModelParameters(version=1, stop=stop)
    caps = ModelCapabilities(version=1, supports_stop=supported)
    assert check_model_parameters(params, capabilities=caps, max_output_tokens=None) == expected


def test_absent_capabilities_do_not_hide_a_known_output_conflict() -> None:
    params = ModelParameters.model_validate(
        {"version": 1, "max_tokens": 7, "top_k": 0, "reasoning": {"effort": "low"}, "stop": ["END"]}
    )
    assert check_model_parameters(params, capabilities=None, max_output_tokens=6) == (
        ParameterIssue("top_k", "unknown"),
        ParameterIssue("max_tokens", "above_max", 6),
        ParameterIssue("reasoning", "unknown"),
        ParameterIssue("stop", "unknown"),
    )


def test_reports_all_issues_in_order_without_modifying_inputs() -> None:
    params = ModelParameters.model_validate(
        {
            "version": 1,
            "temperature": 0.1,
            "top_p": 0.9,
            "top_k": 0,
            "frequency_penalty": -1.0,
            "presence_penalty": 0.0,
            "seed": 0,
            "max_tokens": 10,
            "reasoning": {"effort": "custom"},
            "stop": [" END"],
        }
    )
    caps = ModelCapabilities.model_validate(
        {
            "version": 1,
            "sampling": {
                "temperature": {"supported": True, "min": 0.25},
                "top_p": {"supported": False},
                "frequency_penalty": {"supported": True, "min": -0.5},
                "presence_penalty": {"supported": True, "max": -0.25},
                "seed": {"supported": False},
            },
            "reasoning": {"supported": True, "efforts": ["low"]},
            "supports_stop": False,
        }
    )
    original_params = params.model_dump(exclude_unset=True)
    original_caps = caps.model_dump(exclude_unset=True)
    issues = check_model_parameters(params, capabilities=caps, max_output_tokens=9)
    assert issues == (
        ParameterIssue("temperature", "below_min", 0.25),
        ParameterIssue("top_p", "unsupported"),
        ParameterIssue("top_k", "unknown"),
        ParameterIssue("frequency_penalty", "below_min", -0.5),
        ParameterIssue("presence_penalty", "above_max", -0.25),
        ParameterIssue("seed", "unsupported"),
        ParameterIssue("max_tokens", "above_max", 9),
        ParameterIssue("reasoning.effort", "unsupported_effort"),
        ParameterIssue("stop", "unsupported"),
    )
    assert [issue.field for issue in issues if not issue.is_conflict] == ["top_k"]
    assert params.model_dump(exclude_unset=True) == original_params
    assert caps.model_dump(exclude_unset=True) == original_caps
