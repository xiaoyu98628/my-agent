"""验证第一版模型能力的输入校验、未知值语义、不可变性和 JSON 往返。"""

import json

import pytest
from pydantic import ValidationError

from app.model_provider.capabilities import ModelCapabilities


def test_unknown_false_and_empty_efforts_are_distinct() -> None:
    partial = ModelCapabilities.model_validate(
        {"version": 1, "streaming": False, "reasoning": {"supported": True, "efforts": []}}
    )
    assert partial.streaming is False
    assert partial.tool_calling is None
    assert partial.supports_stop is None
    assert partial.reasoning is not None
    assert partial.reasoning.efforts == ()
    assert partial.reasoning.supports_budget is None
    assert partial.model_dump(mode="json", exclude_none=True) == {
        "version": 1,
        "streaming": False,
        "reasoning": {"supported": True, "efforts": []},
    }
    unknown = ModelCapabilities.model_validate({"version": 1, "reasoning": {"supported": True}})
    assert unknown.reasoning is not None and unknown.reasoning.efforts is None


def test_capabilities_round_trip_preserves_order_and_zero_bounds() -> None:
    data = {
        "version": 1,
        "input_modalities": ["image", "text", "audio", "video", "file"],
        "output_modalities": ["text", "image"],
        "streaming": True,
        "tool_calling": True,
        "parallel_tool_calling": True,
        "structured_output": False,
        "native_web_search": False,
        "prompt_caching": True,
        "supports_stop": False,
        "reasoning": {"supported": True, "efforts": ["low", "custom-high"], "supports_budget": False},
        "sampling": {
            "temperature": {"supported": True, "min": 0.0, "max": 0.0},
            "top_p": {"supported": True, "min": 0.0, "max": 1.0},
            "top_k": {"supported": True, "min": 0},
            "frequency_penalty": {"supported": True, "min": -1.5, "max": 0.0},
            "presence_penalty": {"supported": False},
            "seed": {"supported": True, "min": -1, "max": 0},
        },
    }
    capabilities = ModelCapabilities.model_validate(data)
    assert capabilities.input_modalities == ("image", "text", "audio", "video", "file")
    assert capabilities.reasoning is not None and capabilities.reasoning.efforts == ("low", "custom-high")
    assert capabilities.model_dump(mode="json", exclude_none=True) == data
    assert ModelCapabilities.model_validate_json(json.dumps(data)) == capabilities
    assert ModelCapabilities.model_validate_json(capabilities.model_dump_json(exclude_none=True)) == capabilities


def test_validated_values_do_not_share_mutable_input() -> None:
    items = ["low"]
    caps = ModelCapabilities.model_validate({"version": 1, "reasoning": {"supported": True, "efforts": items}})
    items.append("high")
    assert caps.reasoning is not None and caps.reasoning.efforts == ("low",)
    for target, field in ((caps, "streaming"), (caps.reasoning, "supported")):
        with pytest.raises(ValidationError) as frozen:
            setattr(target, field, False)
        assert frozen.value.errors()[0]["type"] == "frozen_instance"


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"version": None},
        {"version": True},
        {"version": 1.0},
        {"version": "1"},
        {"version": 0},
        {"version": 2},
    ],
)
def test_requires_explicit_integer_version_one(data: dict[str, object]) -> None:
    with pytest.raises(ValidationError) as python_error:
        ModelCapabilities.model_validate(data)
    with pytest.raises(ValidationError) as json_error:
        ModelCapabilities.model_validate_json(json.dumps(data))
    assert python_error.value.errors()[0]["loc"] == json_error.value.errors()[0]["loc"] == ("version",)


@pytest.mark.parametrize(
    "invalid",
    [
        {"input_modalities": []},
        {"input_modalities": ["text", "text"]},
        {"input_modalities": ["unknown"]},
        {"output_modalities": "text"},
        {"output_modalities": ["audio", "audio"]},
        {"streaming": "false"},
        {"supports_stop": 1},
        {"native_web_search": 1},
        {"tool_calling": 0},
        {"parallel_tool_calling": True},
        {"tool_calling": False, "parallel_tool_calling": True},
        {"reasoning": {"supported": False, "efforts": ["low"]}},
        {"reasoning": {"supported": False, "supports_budget": True}},
        {"reasoning": {"supported": True, "efforts": ["high", "high"]}},
        {"reasoning": {"supported": True, "efforts": [""]}},
        {"reasoning": {"supported": True, "efforts": ["too high"]}},
        {"reasoning": {"supported": True, "efforts": [1]}},
        {"reasoning": {"supported": True, "effort": "low"}},
        {"sampling": {"top_k": {"supported": True, "value": 1}}},
        {"temperature": 0.7},
        {"allow_network": True},
    ],
)
def test_rejects_invalid_capabilities_and_unrelated_fields(invalid: dict[str, object]) -> None:
    data = {"version": 1, **invalid}
    with pytest.raises(ValidationError):
        ModelCapabilities.model_validate(data)
    with pytest.raises(ValidationError):
        ModelCapabilities.model_validate_json(json.dumps(data))


@pytest.mark.parametrize(
    ("parameter", "limits"),
    [
        ("temperature", {"min": 0.0}),
        ("temperature", {"supported": False, "min": 0.0}),
        ("temperature", {"supported": True, "min": 2.0, "max": 1.0}),
        ("temperature", {"supported": True, "max": float("inf")}),
        ("temperature", {"supported": True, "min": float("nan")}),
        ("temperature", {"supported": True, "min": "0.5"}),
        ("top_p", {"supported": True, "min": -0.01}),
        ("top_p", {"supported": True, "max": 1.01}),
        ("top_k", {"supported": True, "min": -1}),
        ("top_k", {"supported": True, "max": 1.5}),
        ("top_k", {"supported": True, "min": True}),
        ("frequency_penalty", {"supported": True, "min": float("-inf")}),
        ("presence_penalty", {"supported": True, "max": "0.5"}),
        ("seed", {"supported": True, "min": False}),
        ("seed", {"supported": True, "max": 1.5}),
    ],
)
def test_invalid_sampling_limits(parameter: str, limits: dict[str, object]) -> None:
    with pytest.raises(ValidationError) as failure:
        ModelCapabilities.model_validate({"version": 1, "sampling": {parameter: limits}})
    assert failure.value.errors()[0]["loc"][:2] == ("sampling", parameter)
