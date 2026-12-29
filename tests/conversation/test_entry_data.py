"""验证历史条目的 JSON 契约、内容块分派、引用定位和持久化边界。"""

import json
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.conversation.entry_data import (
    AgentTaskData,
    AssistantMessageData,
    AttachmentBlock,
    ContextCompactedData,
    EntryData,
    EntryKind,
    ModelChangedData,
    QuoteBlock,
    TextBlock,
    ThreadMessageData,
    UserMessageData,
    check_quote_source,
    dump_entry_data,
    validate_entry_data,
)

_TEXT = {"type": "text", "text": "  请解释这一段。\n"}
_QUOTE = {
    "type": "quote",
    "source_thread_id": str(UUID(int=1)),
    "source_entry_id": str(UUID(int=2)),
    "block_index": 1,
    "start": 2,
    "text": "原文",
}
_FILE = {
    "type": "file",
    "attachment_id": str(UUID(int=3)),
    "name": "记录.txt",
    "media_type": "text/plain",
    "size_bytes": 0,
}
_IMAGE = {
    "type": "image",
    "attachment_id": str(UUID(int=4)),
    "name": "结构图.svg",
    "media_type": "image/svg+xml",
    "size_bytes": 1024,
}
_MODEL = {
    "model_id": str(UUID(int=5)),
    "provider_id": str(UUID(int=6)),
    "remote_model_id": "model-a",
    "display_name": "模型 A",
}
_CHANGE = {
    "version": 1,
    "previous": _MODEL,
    "current": {**_MODEL, "model_id": str(UUID(int=7)), "remote_model_id": "model-b", "display_name": "模型 B"},
}
_USAGE = {"before": 12000, "after": 3200, "source": "estimated"}
_COMPACTION = {
    "version": 1,
    "trigger": "manual",
    "through_sequence": 8,
    "token_usage": _USAGE,
}
_SENDER = {"sender_kind": "temporary", "sender_title": "序号讨论"}


def _message(*blocks: object) -> dict[str, object]:
    return {"version": 1, "blocks": list(blocks)}


@pytest.mark.parametrize(
    ("kind", "payload", "schema"),
    [
        ("user_message", _message(_QUOTE, _TEXT, _IMAGE, _FILE), UserMessageData),
        ("assistant_message", _message(_TEXT, _FILE), AssistantMessageData),
        ("model_changed", _CHANGE, ModelChangedData),
        ("context_compacted", _COMPACTION, ContextCompactedData),
        ("thread_message", {**_SENDER, **_message(_QUOTE)}, ThreadMessageData),
        ("agent_task", {**_SENDER, **_message(_QUOTE, _TEXT)}, AgentTaskData),
    ],
)
def test_round_trip_keeps_kind_order_and_snapshots(
    kind: EntryKind, payload: dict[str, object], schema: type[EntryData]
) -> None:
    entry = validate_entry_data(kind, payload)
    assert type(entry) is schema
    assert schema.model_validate_json(json.dumps(payload)) == entry
    assert dump_entry_data(kind, payload) == payload
    stored = dump_entry_data(kind, entry)
    assert stored == payload
    assert validate_entry_data(kind, json.loads(json.dumps(stored))) == entry


def test_automatic_compaction_allows_unknown_or_measured_token_counts() -> None:
    payload = {**_COMPACTION, "trigger": "automatic"}
    del payload["token_usage"]
    entry = validate_entry_data("context_compacted", payload)
    assert isinstance(entry, ContextCompactedData)
    assert entry.trigger == "automatic" and entry.token_usage is None
    assert dump_entry_data("context_compacted", entry) == {**payload, "token_usage": None}

    measured = {**payload, "token_usage": {**_USAGE, "source": "measured"}}
    assert dump_entry_data("context_compacted", measured) == measured


def test_identical_text_uses_the_kind_chosen_by_the_caller() -> None:
    payload = _message(_TEXT)
    user = validate_entry_data("user_message", payload)
    assistant = validate_entry_data("assistant_message", payload)
    assert isinstance(user, UserMessageData)
    assert isinstance(assistant, AssistantMessageData)
    assert user.blocks == assistant.blocks
    with pytest.raises(ValidationError):
        dump_entry_data("assistant_message", user)


def test_unknown_kind_does_not_fall_back_to_a_text_message() -> None:
    row = json.loads('{"kind":"future_message","data":{"version":1,"blocks":[{"type":"text","text":"正文"}]}}')
    with pytest.raises(ValueError, match="不支持的会话条目类型"):
        validate_entry_data(row["kind"], row["data"])


def test_message_is_an_independent_immutable_snapshot() -> None:
    text = {"type": "text", "text": "    return result\n"}
    blocks = [_QUOTE, text, _FILE]
    data = UserMessageData.model_validate({"version": 1, "blocks": blocks})
    blocks.clear()
    text["text"] = "已编辑"
    assert isinstance(data.blocks, tuple)
    quote, body, file = data.blocks
    assert isinstance(quote, QuoteBlock) and quote.source_entry_id == UUID(int=2)
    assert isinstance(body, TextBlock) and body.text == "    return result\n"
    assert isinstance(file, AttachmentBlock) and file.attachment_id == UUID(int=3)
    for target, field in ((data, "blocks"), (body, "text")):
        with pytest.raises(ValidationError) as failure:
            setattr(target, field, None)
        assert failure.value.errors()[0]["type"] == "frozen_instance"


@pytest.mark.parametrize(
    "version",
    [{}, {"version": None}, {"version": 0}, {"version": 2}, {"version": True}, {"version": 1.0}, {"version": "1"}],
)
def test_version_must_be_explicit_integer_one(version: dict[str, object]) -> None:
    payload = {**version, "blocks": [_TEXT]}
    with pytest.raises(ValidationError) as failure:
        validate_entry_data("user_message", payload)
    assert failure.value.errors()[0]["loc"] == ("version",)
    with pytest.raises(ValidationError):
        UserMessageData.model_validate_json(json.dumps(payload))


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        ("user_message", _message()),
        ("user_message", _message(_QUOTE)),
        ("user_message", _message({"type": "text", "text": " \t\n"})),
        ("user_message", _message({"type": "text", "text": 42})),
        ("user_message", _message({"type": "tool_call", "text": "调用工具"})),
        ("user_message", _message({"text": "缺少类型"})),
        ("user_message", {**_message(_TEXT), "approved": True}),
        ("assistant_message", _message()),
        ("assistant_message", _message(_QUOTE, _TEXT)),
        ("assistant_message", _message({**_TEXT, "run_id": str(UUID(int=8))})),
        ("model_changed", _message(_TEXT)),
        ("context_compacted", {**_COMPACTION, "trigger": "unknown"}),
        ("context_compacted", {**_COMPACTION, "through_sequence": 0}),
        ("context_compacted", {**_COMPACTION, "through_sequence": True}),
        ("context_compacted", {**_COMPACTION, "summary": "摘要正文只保存在压缩表。"}),
        ("context_compacted", {**_COMPACTION, "token_usage": {**_USAGE, "before": 0}}),
        ("context_compacted", {**_COMPACTION, "token_usage": {**_USAGE, "after": -1}}),
        ("context_compacted", {**_COMPACTION, "token_usage": {**_USAGE, "after": "1200"}}),
        ("context_compacted", {**_COMPACTION, "token_usage": {**_USAGE, "source": "unknown"}}),
        ("context_compacted", {**_COMPACTION, "token_usage": {**_USAGE, "total": 12000}}),
        ("thread_message", _message(_TEXT)),
        ("thread_message", {**_SENDER, **_message(_TEXT), "sender_kind": "unknown"}),
        ("thread_message", {**_SENDER, **_message(_TEXT), "sender_title": "  "}),
        ("thread_message", {**_SENDER, **_message(_TEXT), "delivery_id": str(UUID(int=9))}),
        ("agent_task", {**_SENDER, **_message(_QUOTE, _FILE)}),
        ("agent_task", {**_SENDER, **_message(_TEXT), "approved": True}),
    ],
)
def test_read_and_write_reject_invalid_entries(kind: EntryKind, payload: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        validate_entry_data(kind, payload)
    with pytest.raises(ValidationError):
        dump_entry_data(kind, payload)


def test_dump_revalidates_changes_to_nested_instances() -> None:
    message = AssistantMessageData.model_validate(_message(_TEXT))
    blank = message.blocks[0].model_copy(update={"text": "  "})
    modified = message.model_copy(update={"blocks": (blank,)})
    with pytest.raises(ValidationError) as failure:
        dump_entry_data("assistant_message", modified)
    assert failure.value.errors()[0]["loc"] == ("blocks", 0, "text", "text")


def test_unpaired_surrogate_is_rejected_before_it_can_break_json_output() -> None:
    # 标准库会保留 JSON 转义里的孤立代理码点，后续 UTF-8 编码无法表示它。
    block = json.loads(r'{"type":"text","text":"\ud800"}')
    with pytest.raises(ValidationError) as failure:
        dump_entry_data("user_message", _message(block))
    assert failure.value.errors()[0]["loc"] == ("blocks", 0, "text", "text")


def test_dump_keeps_required_fields_when_revalidating_a_reconstructed_block() -> None:
    # 从已知字段重建的实例可以带有独立的字段设置记录，持久化时仍须保留所有必填值。
    block = TextBlock.model_construct(_fields_set={"type"}, type="text", text="原始正文")
    entry = AssistantMessageData(version=1, blocks=(block,))
    stored = dump_entry_data("assistant_message", entry)
    assert stored == _message({"type": "text", "text": "原始正文"})
    assert validate_entry_data("assistant_message", stored) == entry


@pytest.mark.parametrize("block", [_FILE, _IMAGE, {**_IMAGE, "media_type": "IMAGE/PNG"}])
def test_user_can_send_an_attachment_without_text(block: dict[str, object]) -> None:
    assert dump_entry_data("user_message", _message(block)) == _message(block)


@pytest.mark.parametrize(
    "changes",
    [
        {"attachment_id": "invalid"},
        {"name": " "},
        {"size_bytes": -1},
        {"size_bytes": True},
        {"size_bytes": "10"},
        {"media_type": "application/pdf"},
        {"media_type": "image/"},
        {"media_type": "image/a/b"},
        pytest.param({"media_type": "image/;"}, id="invalid-subtype"),
        pytest.param({"media_type": "image/\x00png"}, id="nul-in-subtype"),
        {"path": "/private/example.png"},
    ],
)
def test_invalid_image_metadata_is_rejected(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        validate_entry_data("user_message", _message({**_IMAGE, **changes}))


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"display_name": "仅改名"},
        {"model_id": "invalid"},
        {"remote_model_id": " model-b"},
        {"remote_model_id": "model-b\n"},
        {"model_id": str(UUID(int=7)), "display_name": "模型\tB"},
    ],
)
def test_model_change_rejects_same_identity_and_invalid_names(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        validate_entry_data("model_changed", {**_CHANGE, "current": {**_MODEL, **changes}})


def test_unknown_model_fields_cannot_persist_or_expose_values_in_error_text() -> None:
    payload = {**_CHANGE, "previous": {**_MODEL, "api_key": "private-test-marker"}}
    with pytest.raises(ValidationError) as failure:
        dump_entry_data("model_changed", payload)
    assert failure.value.errors()[0]["loc"] == ("previous", "api_key")
    assert "private-test-marker" not in str(failure.value)


@pytest.mark.parametrize(
    "changes",
    [
        {"source_thread_id": "T1"},
        {"source_entry_id": "E6"},
        {"block_index": -1},
        {"start": -1},
        {"start": True},
        {"text": " "},
    ],
)
def test_invalid_quote_is_rejected_before_source_lookup(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        validate_entry_data("user_message", _message({**_QUOTE, **changes}, _TEXT))


def test_quote_matches_unicode_code_points_in_the_selected_block() -> None:
    source = UserMessageData.model_validate(_message(_FILE, {"type": "text", "text": "🚀 原文与原文"}))
    for start in (2, 5):
        check_quote_source(QuoteBlock.model_validate({**_QUOTE, "start": start}), source)

    for changes in ({"start": 3}, {"start": 20}, {"text": "原文改"}, {"block_index": 0}, {"block_index": 2}):
        with pytest.raises(ValueError, match="引用"):
            check_quote_source(QuoteBlock.model_validate({**_QUOTE, **changes}), source)


def test_history_markers_and_nested_quotes_are_not_source_text() -> None:
    quote = QuoteBlock.model_validate({**_QUOTE, "block_index": 0, "start": 0})
    forwarded = ThreadMessageData.model_validate({**_SENDER, **_message(_QUOTE)})
    with pytest.raises(ValueError, match="引用"):
        check_quote_source(quote, forwarded)
    with pytest.raises(ValueError, match="引用"):
        check_quote_source(quote, ModelChangedData.model_validate(_CHANGE))
    with pytest.raises(ValueError, match="不支持引用"):
        check_quote_source(quote, ContextCompactedData.model_validate(_COMPACTION))
