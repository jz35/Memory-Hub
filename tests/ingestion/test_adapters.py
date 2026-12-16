"""Tests pin visible conversation semantics, never hidden reasoning or config capture."""

import json

import pytest

from memory_hub.ingestion.adapters import parse_record, parse_cursor_text
from memory_hub.storage.sanitize import sanitize


def test_codex_analysis_channel_is_never_collected():
    record = {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "assistant",
            "channel": "analysis",
            "content": [{"type": "output_text", "text": "private chain"}],
        },
    }
    assert parse_record("codex", json.dumps(record)) is None


def test_cursor_actual_transcript_role_is_on_outer_record():
    assert (
        parse_record(
            "cursor",
            json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": "验证码"}]}}),
        ).text
        == "验证码"
    )
    assert parse_record("cursor", '{"type":"turn_ended","status":"completed"}') is None


@pytest.mark.parametrize("tool", ["codex", "cursor"])
def test_unknown_json_schema_is_reported(tool):
    with pytest.raises(ValueError, match="unsupported"):
        parse_record(tool, "{}")


def test_unknown_nested_codex_message_schema_is_reported():
    with pytest.raises(ValueError, match="unsupported"):
        parse_record("codex", '{"type":"response_item","payload":{"type":"future_message","text":"lost"}}')


def record(payload):
    return json.dumps(payload, ensure_ascii=False)


def test_codex_visible_message_and_origin():
    event = parse_record(
        "codex",
        record(
            {
                "type": "response_item",
                "timestamp": "2026-10-21T10:00:00Z",
                "payload": {
                    "type": "message",
                    "id": "msg1",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "验证码改成5分钟"}],
                },
            }
        ),
    )
    assert event.role == "user"
    assert event.text == "验证码改成5分钟"
    assert event.native_id == "msg1"


@pytest.mark.parametrize(
    "role,text",
    [
        ("developer", "policy"),
        ("system", "policy"),
        ("user", "<environment_context>private</environment_context>"),
        ("user", "<memory_hub_context>old injected text</memory_hub_context>"),
    ],
)
def test_injected_context_is_not_new_user_memory(role, text):
    assert (
        parse_record(
            "codex",
            record(
                {
                    "type": "response_item",
                    "payload": {"type": "message", "role": role, "content": [{"text": text}]},
                }
            ),
        )
        is None
    )


def test_codex_metadata_and_tool_evidence_are_separate():
    meta = parse_record(
        "codex", record({"type": "session_meta", "payload": {"id": "session1", "cwd": "E:/Example/a"}})
    )
    assert meta.session_id == "session1" and meta.cwd == "E:/Example/a"
    assert meta.kind == "main" and meta.parent_session_id == ""
    out = parse_record(
        "codex",
        record(
            {
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "id": "call1",
                    "command": "python -m pytest",
                    "aggregated_output": "3 passed",
                    "exit_code": 0,
                },
            }
        ),
    )
    assert out.role == "tool" and out.evidence["exit_code"] == 0
    assert out.evidence["status"] == "succeeded"
    assert "3 passed" in out.text


def test_codex_duplicate_event_representation_and_reasoning_ignored():
    assert (
        parse_record(
            "codex", record({"type": "event_msg", "payload": {"type": "user_message", "message": "hello"}})
        )
        is None
    )
    assert (
        parse_record(
            "codex",
            record({"type": "response_item", "payload": {"type": "reasoning", "summary": "internal"}}),
        )
        is None
    )
    compaction = {"type": "compaction", "id": "c1", "encrypted_content": "opaque"}
    assert parse_record("codex", record({"type": "response_item", "payload": compaction})) is None


def test_cursor_jsonl_and_text_keep_both_roles():
    event = parse_record(
        "cursor",
        record(
            {
                "type": "assistant",
                "id": "c1",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "secret"},
                        {"type": "text", "text": "已经完成，未运行测试"},
                    ],
                },
            }
        ),
    )
    assert event.text == "已经完成，未运行测试" and event.role == "assistant"
    events = parse_cursor_text("user:\n<user_query>登录功能</user_query>\n\nassistant:\n使用邮箱验证码\n")
    assert [(e.role, e.text) for e in events] == [("user", "登录功能"), ("assistant", "使用邮箱验证码")]


def test_malformed_unknown_and_secret_redaction():
    with pytest.raises(ValueError, match="JSON"):
        parse_record("codex", "{broken}")
    with pytest.raises(ValueError, match="unsupported"):
        parse_record("other", "{}")
    assert sanitize('api_key="abcdef123456789"').find("abcdef123456789") == -1
    assert "[REDACTED]" in sanitize("Bearer secret-token-value")


def test_codex_session_meta_keeps_subagent_and_guardian_lineage():
    spawned = parse_record("codex", record({
        "type": "session_meta",
        "payload": {
            "id": "child",
            "parent_thread_id": "parent",
            "thread_source": "subagent",
            "source": {"subagent": {"thread_spawn": {
                "parent_thread_id": "parent",
                "agent_path": "/root/mvp_review",
                "agent_nickname": "Mencius",
            }}},
        },
    }))
    assert spawned.kind == "subagent"
    assert spawned.parent_session_id == "parent"
    assert spawned.agent_label == "Mencius"
    guardian = parse_record("codex", record({
        "type": "session_meta",
        "payload": {
            "id": "review",
            "parent_thread_id": "parent",
            "thread_source": "guardian_review",
            "source": {"subagent": {"other": "guardian"}},
        },
    }))
    assert guardian.kind == "guardian" and guardian.agent_label == "guardian"
    assert guardian.parent_session_id == "parent"


def test_codex_configuration_update_is_not_conversation_memory():
    assert parse_record('codex', record({'type':'response_item', 'payload':{
        'type':'configuration_update', 'reasoning':{'effort':'high'}}})) is None
