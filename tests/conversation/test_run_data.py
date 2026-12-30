"""验证 Run、Attempt 和 Step 的状态边界、执行快照、委派结果契约和 JSON 持久化。"""

import json
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid7

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from app.conversation.run_data import (
    AgentTaskRunData,
    AttemptStartReason,
    AttemptStatus,
    ChatRunData,
    CompactedResult,
    CompactionRunData,
    EntryRef,
    RunAgentSnapshot,
    RunKind,
    RunModelSnapshot,
    RunStatus,
    SkippedResult,
    StepKind,
    StepStatus,
    dump_run_data,
    validate_run_data,
)
from app.model_provider.capabilities import ModelCapabilities
from app.model_provider.model_types import ModelInfo, ModelInput, PreparedRuntime
from app.model_provider.parameters import ModelParameters
from app.model_provider.provider_types import ProviderInfo, ProviderInput
from tests.conversation.factories import agent_snapshot, model_ref, run_model_snapshot


class _Review(BaseModel):
    compatible: bool
    findings: list[str]


_SCHEMAS = {"review.v1": _Review}
_INPUT = {"version": 1, "entry_sequence": 21}
_REPLY = {"version": 1, "entry_sequence": 25}
_TASK = {**_INPUT, "result_schema": "review.v1"}
_REVIEW = {"compatible": False, "findings": ["缺少迁移路径"]}
_COMPACTION = {"version": 1, "history_through_sequence": 100, "target_context_tokens": 32000, "keep_recent_turns": 0}
_COMPACTED = {"version": 1, "outcome": "compacted", "compaction_id": str(UUID(int=3))}
_SKIPPED = {"version": 1, "outcome": "skipped", "reason": "within_budget"}


def _review_result(data: object, *, schema: str = "review.v1") -> dict[str, object]:
    return {**_REPLY, "structured_output": {"schema_key": schema, "data": data}}


def _run(kind: RunKind = "chat", *, status: RunStatus = "completed") -> dict[str, object]:
    role = {"chat": "default", "agent_task": "reviewer", "context_compaction": "context_compactor"}[kind]
    result = _COMPACTED if kind == "context_compaction" else _REPLY
    return {
        "kind": kind,
        "status": status,
        "input_data": _COMPACTION if kind == "context_compaction" else _INPUT,
        "result_data": result if status == "completed" else None,
        "model_snapshot": run_model_snapshot(model_ref("模型 A")),
        "agent_snapshot": agent_snapshot(role),
    }


@pytest.mark.parametrize(
    ("kind", "schema"),
    [("chat", ChatRunData), ("agent_task", AgentTaskRunData), ("context_compaction", CompactionRunData)],
)
def test_kind_selects_schema_and_only_four_columns_are_persisted(kind: RunKind, schema: type[BaseModel]) -> None:
    payload = _run(kind)
    run = validate_run_data(payload)
    assert type(run) is schema
    stored = dump_run_data(run)
    assert stored == {key: value for key, value in payload.items() if key not in {"kind", "status"}}
    assert dump_run_data(payload) == stored
    assert validate_run_data({"kind": kind, "status": "completed", **json.loads(json.dumps(stored))}) == run
    if isinstance(run, CompactionRunData):
        assert isinstance(run.result_data, CompactedResult)
        assert run.result_data.compaction_id == UUID(int=3)
        assert run.input_data.keep_recent_turns == 0


@pytest.mark.parametrize("status", ["queued", "running", "waiting", "cancelling", "failed", "cancelled"])
def test_only_completed_runs_have_results(status: RunStatus) -> None:
    payload = _run(status=status)
    assert dump_run_data(payload)["result_data"] is None
    with pytest.raises(ValidationError, match="执行状态与最终结果不一致"):
        validate_run_data({**payload, "result_data": _REPLY})


def test_attempt_status_and_start_reason_are_separate_from_run_state() -> None:
    statuses = TypeAdapter(AttemptStatus)
    reasons = TypeAdapter(AttemptStartReason)
    for status in ("running", "waiting", "cancelling", "completed", "failed", "cancelled", "interrupted"):
        assert statuses.validate_python(status) == status
    for reason in ("initial", "retry", "recovery"):
        assert reasons.validate_python(reason) == reason

    with pytest.raises(ValidationError, match="literal_error"):
        statuses.validate_python("queued")
    for reason in ("approval", "user_input", "child_runs", "retry_backoff", "resume"):
        with pytest.raises(ValidationError, match="literal_error"):
            reasons.validate_python(reason)
    with pytest.raises(ValidationError, match="literal_error"):
        validate_run_data({**_run(status="running"), "status": "interrupted"})


def test_step_types_keep_operations_separate_from_run_kinds_and_wait_reasons() -> None:
    kinds = TypeAdapter(StepKind)
    statuses = TypeAdapter(StepStatus)
    for kind in ("model_call", "tool_call", "approval", "user_input", "agent_dispatch", "context_compaction"):
        assert kinds.validate_python(kind) == kind
    for status in ("pending", "running", "waiting", "completed", "failed", "cancelled", "skipped", "interrupted"):
        assert statuses.validate_python(status) == status
    for invalid in ("agent_task", "chat", "child_runs", "retry_backoff"):
        with pytest.raises(ValidationError, match="literal_error"):
            kinds.validate_python(invalid)
    for invalid in ("queued", "cancelling", "retry"):
        with pytest.raises(ValidationError, match="literal_error"):
            statuses.validate_python(invalid)


@pytest.mark.parametrize("column", ["input_data", "result_data", "model_snapshot", "agent_snapshot"])
def test_each_column_requires_its_own_version_and_rejects_extra_data(column: str) -> None:
    payload = _run()
    original = payload[column]
    assert isinstance(original, dict)
    unversioned = {key: value for key, value in original.items() if key != "version"}
    for invalid in (unversioned, {**original, "version": True}, {**original, "version": 2}, {**original, "extra": 1}):
        with pytest.raises(ValidationError) as failure:
            dump_run_data({**payload, column: invalid})
        assert failure.value.errors()[0]["loc"][:2] == ("chat", column)


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "unknown"},
        {"status": "done"},
        {"result_data": None},
        {"input_data": _TASK},
        {"input_data": _COMPACTION},
        {"result_data": _SKIPPED},
        {"result_data": _review_result(_REVIEW)},
        {"result_data": _INPUT},
        {"result_data": {**_REPLY, "entry_sequence": 20}},
        {"input_data": {**_INPUT, "entry_sequence": 0}},
        {"input_data": {**_INPUT, "entry_sequence": "21"}},
        {"input_data": {**_INPUT, "entry_sequence": True}},
        {"result_data": {**_REPLY, "entry_sequence": 2**63}},
    ],
)
def test_chat_rejects_wrong_kinds_states_and_sequence_boundaries(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        dump_run_data({**_run(), **changes})


def test_dump_keeps_required_fields_of_a_reconstructed_input() -> None:
    # 重建的模型可以带有独立的字段设置记录，必填字段不能因此在写入时消失。
    entry = EntryRef.model_construct(_fields_set={"version"}, version=1, entry_sequence=21)
    payload = {**_run(), "input_data": entry}
    stored = dump_run_data(payload)
    assert stored["input_data"] == _INPUT
    assert validate_run_data({**payload, **stored}) == validate_run_data(payload)


def test_schema_must_be_known_even_while_waiting_for_execution() -> None:
    payload = {**_run("agent_task", status="queued"), "input_data": _TASK}
    for registry in (None, {}, {"review.v2": _Review}):
        with pytest.raises(ValueError, match="未知的结构化结果契约"):
            validate_run_data(payload, schemas=registry)
    assert dump_run_data(payload, schemas=_SCHEMAS)["result_data"] is None


def test_delegated_output_is_revalidated_even_after_mutation_inside_frozen_instance() -> None:
    payload = {**_run("agent_task"), "input_data": _TASK, "result_data": _review_result(_REVIEW)}
    run = validate_run_data(payload, schemas=_SCHEMAS)
    assert isinstance(run, AgentTaskRunData) and run.result_data is not None
    output = run.result_data.structured_output
    assert output is not None and output.schema_key == run.input_data.result_schema
    assert dump_run_data(run, schemas=_SCHEMAS)["result_data"] == payload["result_data"]
    output.data["compatible"] = "false"
    with pytest.raises(ValueError):
        dump_run_data(run, schemas=_SCHEMAS)


@pytest.mark.parametrize(
    ("task", "result"),
    [
        (_INPUT, _review_result(_REVIEW)),
        (_TASK, _REPLY),
        (_TASK, _review_result(_REVIEW, schema="review.v2")),
        (_TASK, _review_result({"compatible": True})),
        (_TASK, _review_result({**_REVIEW, "compatible": "false"})),
        (_TASK, _review_result({**_REVIEW, "approved": True})),
        (_TASK, _review_result({**_REVIEW, "findings": [object()]})),
        (_TASK, _review_result({**_REVIEW, "findings": [float("inf")]})),
    ],
)
def test_delegated_output_must_match_request_and_schema(task: object, result: object) -> None:
    with pytest.raises(ValueError):
        dump_run_data({**_run("agent_task"), "input_data": task, "result_data": result}, schemas=_SCHEMAS)


def test_delegated_output_rejects_unpaired_surrogate_before_persistence() -> None:
    # 即使符合 list[str]，JSON 转义带入的孤立代理码点也不能作为 UTF-8 原文输出。
    findings = json.loads(r'["\ud800"]')
    result = _review_result({**_REVIEW, "findings": findings})
    with pytest.raises(ValueError):
        dump_run_data({**_run("agent_task"), "input_data": _TASK, "result_data": result}, schemas=_SCHEMAS)


def test_external_schema_failure_does_not_expose_agent_output() -> None:
    # 注册的业务模型可能使用 Pydantic 默认错误格式，执行边界仍需保护原文。
    result = _review_result({**_REVIEW, "compatible": "private-test-marker"})
    with pytest.raises(ValueError) as failure:
        dump_run_data({**_run("agent_task"), "input_data": _TASK, "result_data": result}, schemas=_SCHEMAS)
    assert "private-test-marker" not in str(failure.value)


@pytest.mark.parametrize("reason", ["insufficient_history", "already_compacted", "within_budget"])
def test_skipping_compaction_is_a_completed_result_without_summary(reason: str) -> None:
    result = {**_SKIPPED, "reason": reason}
    run = validate_run_data({**_run("context_compaction"), "result_data": result})
    assert isinstance(run.result_data, SkippedResult)
    assert dump_run_data(run)["result_data"] == result


@pytest.mark.parametrize(
    "changes",
    [
        {"input_data": _INPUT},
        {"input_data": {**_COMPACTION, "history_through_sequence": 0}},
        {"input_data": {**_COMPACTION, "target_context_tokens": 0}},
        {"input_data": {**_COMPACTION, "keep_recent_turns": -1}},
        {"result_data": _REPLY},
        {"result_data": {**_COMPACTED, "compaction_id": "invalid"}},
        {"result_data": {**_COMPACTED, "summary": "摘要正文"}},
        {"result_data": {**_COMPACTED, "reason": "already_compacted"}},
        {"result_data": {**_SKIPPED, "compaction_id": str(UUID(int=1))}},
        {"result_data": {**_SKIPPED, "reason": "failed"}},
        {"agent_snapshot": {**agent_snapshot("context_compactor"), "role_key": "reviewer"}},
        {"agent_snapshot": {**agent_snapshot("context_compactor"), "tool_names": ["read_file"]}},
        {"agent_snapshot": {**agent_snapshot(), "role_key": "context_compactor", "tool_names": []}},
    ],
)
def test_compaction_rejects_invalid_policy_result_and_role(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        validate_run_data({**_run("context_compaction"), **changes})


@pytest.mark.parametrize(
    "changes",
    [
        {"role_key": "bad role"},
        {"role_revision": 0},
        {"display_name": "主\n助手"},
        {"instructions": " \n "},
        {"instructions": "\ud800"},
        {"tool_names": ["read_file", "read_file"]},
        {"delegation": {"enabled": True, "allowed_roles": []}},
        {"delegation": {"enabled": True, "allowed_roles": ["reviewer", "reviewer"]}},
        {"delegation": {"enabled": False, "allowed_roles": ["reviewer"]}},
        {"limits": {"max_steps": 0, "max_delegation_depth": 1}},
        {"limits": {"max_steps": 30, "max_delegation_depth": 0}},
        {"approved": True},
    ],
)
def test_role_requires_consistent_delegation_and_excludes_authorization(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        RunAgentSnapshot.model_validate({**agent_snapshot(), **changes})


def test_prepared_snapshot_persists_effective_parameters_without_connection_or_credentials() -> None:
    now = datetime.now(UTC)
    provider = ProviderInfo(
        id=uuid7(),
        config=ProviderInput(
            name="测试供应商", base_url="https://example.test/v1", credential_id=uuid7(), enabled=True
        ),
        created_at=now,
        updated_at=now,
        revision=3,
    )
    model = ModelInfo(
        id=uuid7(),
        config=ModelInput(
            provider_id=provider.id,
            remote_model_id="chat-v1",
            display_name="模型 A",
            enabled=True,
            context_window=65536,
            max_output_tokens=8192,
            capabilities=ModelCapabilities(version=1, input_modalities=("text",), streaming=True),
            default_parameters=ModelParameters(version=1, temperature=0.8, max_tokens=4096, top_p=0.9),
        ),
        created_at=now,
        updated_at=now,
        revision=5,
    )
    parameters, issues = model.config.resolve_parameters(ModelParameters(version=1, temperature=0.2, top_p=None))
    prepared = PreparedRuntime(model=model, provider=provider, parameters=parameters, issues=issues)
    snapshot = RunModelSnapshot.from_prepared(prepared)
    reference = {
        "model_id": str(model.id),
        "provider_id": str(provider.id),
        "remote_model_id": "chat-v1",
        "display_name": "模型 A",
    }
    expected = run_model_snapshot(reference)
    expected["parameters"] = {"version": 1, "temperature": 0.2, "max_tokens": 4096, "top_p": None}
    assert dump_run_data({**_run(), "model_snapshot": snapshot})["model_snapshot"] == expected
    restored = RunModelSnapshot.model_validate_json(json.dumps(expected))
    assert restored == snapshot and restored.parameters is not None
    assert restored.parameters.model_fields_set == {"version", "temperature", "top_p", "max_tokens"}
    with pytest.raises(ValueError, match="模型与供应商不匹配"):
        RunModelSnapshot.from_prepared(replace(prepared, provider=replace(provider, id=uuid7())))


def test_unknown_model_capabilities_and_explicit_nulls_survive_round_trip() -> None:
    model = run_model_snapshot(model_ref("模型 A"))
    model.update(capabilities=None, max_output_tokens=None, context_window=None)
    assert dump_run_data({**_run(), "model_snapshot": model})["model_snapshot"] == model
    model["parameters"] = None
    assert dump_run_data({**_run(), "model_snapshot": model})["model_snapshot"] == model


@pytest.mark.parametrize(
    "changes",
    [
        {"model_revision": True},
        {"provider_revision": 2**63},
        {"provider_name": " "},
        {"protocol": "unknown"},
        {"context_window": 2**31},
        {"parameters": {"version": 1, "max_tokens": 8193}},
        {"parameters": {"version": 1, "temperature": float("nan")}},
        {"parameters": ModelParameters(version=1).model_copy(update={"max_tokens": 0})},
        {"capabilities": ModelCapabilities(version=1).model_copy(update={"parallel_tool_calling": True})},
        {
            "capabilities": {"version": 1, "sampling": {"temperature": {"supported": False}}},
            "parameters": {"version": 1, "temperature": 0.2},
        },
    ],
)
def test_invalid_config_and_known_conflicts_are_rejected(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        RunModelSnapshot.model_validate({**run_model_snapshot(model_ref("模型 A")), **changes})


@pytest.mark.parametrize("key", ["api_key", "credential_id", "base_url", "auth"])
def test_connection_details_are_rejected_without_exposing_values(key: str) -> None:
    model = {**run_model_snapshot(model_ref("模型 A")), key: "private-test-marker"}
    with pytest.raises(ValidationError) as failure:
        dump_run_data({**_run(), "model_snapshot": model})
    assert failure.value.errors()[0]["loc"] == ("chat", "model_snapshot", key)
    assert "private-test-marker" not in str(failure.value)


def test_invalid_parameter_instance_does_not_expose_value_in_serializer_error() -> None:
    invalid = ModelParameters(version=1).model_copy(update={"temperature": "private-test-marker"})
    model = {**run_model_snapshot(model_ref("模型 A")), "parameters": invalid}
    with pytest.raises(ValidationError) as failure:
        dump_run_data({**_run(), "model_snapshot": model})
    assert "private-test-marker" not in str(failure.value)


@pytest.mark.parametrize(
    ("field", "misplaced"),
    [("capabilities", ModelParameters(version=1)), ("parameters", ModelCapabilities(version=1))],
)
def test_config_instances_are_not_interchangeable_even_when_only_version_is_set(field: str, misplaced: object) -> None:
    with pytest.raises(ValidationError):
        RunModelSnapshot.model_validate({**run_model_snapshot(model_ref("模型 A")), field: misplaced})
