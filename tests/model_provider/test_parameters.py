"""验证生成参数的严格校验、推理标识、序列化和多层覆盖行为。"""

import json

import pytest
from pydantic import ValidationError

from app.model_provider.capabilities import ModelCapabilities
from app.model_provider.parameters import ModelParameters, ReasoningParameters


def test_parameters_round_trip_preserves_zero_and_whitespace() -> None:
    data = {
        "version": 1,
        "temperature": 0.0,
        "top_p": 0.0,
        "top_k": 0,
        "max_tokens": 1,
        "frequency_penalty": 0.0,
        "presence_penalty": -0.5,
        "seed": 0,
        "stop": ["\n\n", " END", "END", " "],
        "reasoning": {"effort": "custom-high"},
    }
    params = ModelParameters.model_validate(data)
    assert params.stop == ("\n\n", " END", "END", " ")
    assert params.model_dump(mode="json", exclude_none=True) == data
    assert ModelParameters.model_validate_json(json.dumps(data)) == params
    assert ModelParameters.model_validate_json(params.model_dump_json(exclude_none=True)) == params


@pytest.mark.parametrize(
    "data",
    [{}, {"version": None}, {"version": True}, {"version": 1.0}, {"version": "1"}, {"version": 0}, {"version": 2}],
)
def test_parameters_require_integer_version_one(data: dict[str, object]) -> None:
    with pytest.raises(ValidationError) as failure:
        ModelParameters.model_validate(data)
    assert failure.value.errors()[0]["loc"] == ("version",)
    with pytest.raises(ValidationError):
        ModelParameters.model_validate_json(json.dumps(data))


def test_stop_sequences_do_not_share_mutable_input() -> None:
    stops = [" END"]
    params = ModelParameters.model_validate({"version": 1, "stop": stops, "reasoning": {"budget_tokens": 64}})
    stops.append("another")
    assert params.stop == (" END",)
    assert params.reasoning is not None
    for target, field in ((params, "stop"), (params.reasoning, "budget_tokens")):
        with pytest.raises(ValidationError) as frozen:
            setattr(target, field, None)
        assert frozen.value.errors()[0]["type"] == "frozen_instance"


@pytest.mark.parametrize(
    "invalid",
    [
        {"temperature": "0.7"},
        {"temperature": False},
        {"top_p": -0.01},
        {"top_p": 1.01},
        {"top_k": -1},
        {"top_k": 1.0},
        {"max_tokens": 0},
        {"max_tokens": -1},
        {"max_tokens": True},
        {"seed": False},
        {"stop": "END"},
        {"stop": [""]},
        {"stop": ["END", "END"]},
        {"stop": [1]},
        {"reasoning": {}},
        {"reasoning": {"effort": None, "budget_tokens": None}},
        {"reasoning": {"effort": "low", "budget_tokens": 1}},
        {"reasoning": {"budget_tokens": 0}},
        {"reasoning": {"budget_tokens": True}},
        {"reasoning": {"effort": "high", "enabled": True}},
        {"api_key": "example"},
        {"base_url": "https://example.test"},
        {"allow_network": True},
    ],
)
def test_invalid_parameters_rejected_from_dict_and_json(invalid: dict[str, object]) -> None:
    data = {"version": 1, **invalid}
    with pytest.raises(ValidationError):
        ModelParameters.model_validate(data)
    with pytest.raises(ValidationError):
        ModelParameters.model_validate_json(json.dumps(data))


@pytest.mark.parametrize("field", ["temperature", "frequency_penalty", "presence_penalty"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_numbers_rejected(field: str, value: float) -> None:
    with pytest.raises(ValidationError) as failure:
        ModelParameters.model_validate({"version": 1, field: value})
    assert failure.value.errors()[0]["loc"] == (field,)


@pytest.mark.parametrize("effort", ["", "high ", "a\tb", "\x00", "x\x1fy", "\x7f", "\x80", "lo\x9fw"])
def test_effort_rejected_in_both_capabilities_and_parameters(effort: str) -> None:
    # 两个业务模型必须对同一个远端等级标识执行相同的限制。
    with pytest.raises(ValidationError) as cap_error:
        ModelCapabilities.model_validate({"version": 1, "reasoning": {"supported": True, "efforts": [effort]}})
    assert cap_error.value.errors()[0]["loc"] == ("reasoning", "efforts", 0)
    with pytest.raises(ValidationError) as param_error:
        ModelParameters.model_validate({"version": 1, "reasoning": {"effort": effort}})
    assert param_error.value.errors()[0]["loc"] == ("reasoning", "effort")


def test_omission_and_explicit_clear_survive_override_serialization() -> None:
    base = ModelParameters(version=1, temperature=0.7, top_p=0.9, seed=42)
    patch = ModelParameters(version=1, temperature=0.0, top_p=None)
    data = patch.model_dump(mode="json", exclude_unset=True)
    assert data == {"version": 1, "temperature": 0.0, "top_p": None}
    restored = ModelParameters.model_validate(data)
    merged = base.with_overrides(restored)
    assert (merged.temperature, merged.top_p, merged.seed) == (0.0, None, 42)
    assert merged.model_dump(exclude_unset=True) == {**data, "seed": 42}
    assert merged.model_dump(exclude_none=True) == {"version": 1, "temperature": 0.0, "seed": 42}


def test_overrides_replace_reasoning_and_stop_without_changing_other_sessions() -> None:
    original = ModelParameters(version=1, stop=("A", "B"), reasoning=ReasoningParameters(effort="low"), seed=42)
    first = original.with_overrides(
        ModelParameters(version=1, stop=("C",), reasoning=ReasoningParameters(budget_tokens=1))
    )
    assert first.stop == ("C",)
    assert first.reasoning is not None and first.reasoning.budget_tokens == 1 and first.reasoning.effort is None
    second = original.with_overrides(ModelParameters(version=1, stop=(), seed=0))
    assert second.stop == () and second.seed == 0
    assert second.reasoning is not None and second.reasoning.effort == "low"
    assert original.stop == ("A", "B") and original.seed == 42
    cleared = first.with_overrides(ModelParameters(version=1, stop=None, reasoning=None))
    assert cleared.model_dump(exclude_unset=True) == {"version": 1, "stop": None, "reasoning": None, "seed": 42}


def test_multilevel_overrides_keep_prior_clears_and_use_last_explicit_value() -> None:
    base = ModelParameters(version=1, top_p=1.0, temperature=0.7, max_tokens=8192)
    agent = ModelParameters(version=1, temperature=0.5, top_p=None)
    session = ModelParameters(version=1, max_tokens=4096)
    request = ModelParameters(version=1, temperature=0.0)
    effective = base.with_overrides(agent).with_overrides(session).with_overrides(request)
    expected = {"version": 1, "top_p": None, "temperature": 0.0, "max_tokens": 4096}
    assert effective.model_dump(exclude_unset=True) == expected
    combined = agent.with_overrides(session).with_overrides(request)
    assert base.with_overrides(combined).model_dump(exclude_unset=True) == expected
