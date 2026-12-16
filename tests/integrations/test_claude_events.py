import json
import pytest
from memory_hub.integrations.runners.claude_events import ClaudeStream


def stream():
    s = ClaudeStream("attempt", "model", ("credential-value",), {"mcp__hub__read"})
    s.feed(json.dumps(dict(type="system", subtype="init", session_id="s", model="model")))
    return s


def block(s, role, uid, *content):
    return s.feed(json.dumps(dict(type=role, uuid=uid, message=dict(content=content))))


def finish(s, code=0, error=False):
    s.feed(
        json.dumps(
            dict(type="result", subtype="success", is_error=error, result="402 balance" if error else "done")
        )
    )
    return s.result(code)


def test_visible_only_redacted_and_stable():
    s = stream()
    data = [dict(type="thinking", thinking="private"), dict(type="text", text="credential-value")]
    events = block(s, "assistant", "msg", *data)
    assert len(events) == 1 and events[0].source_key == "msg:1"
    assert "credential-value" not in events[0].text
    assert not block(s, "assistant", "msg", *data)
    assert "private" not in str(s.feed('{"type":"unknown","text":"private"}'))
    assert finish(s).validated


def test_recurring_unknown_records_emit_one_diagnostic_per_attempt():
    s = stream()
    packet = '{"type":"unknown","text":"private"}'
    assert [event.text for event in s.feed(packet)] == ["unknown_record"]
    assert all(not s.feed(packet) for _ in range(92))
    assert [event.text for event in s.feed("invalid json")] == ["invalid_record"]
    assert [event.text for event in stream().feed(packet)] == ["unknown_record"]


def test_result_requires_receipts_and_correct_exit():
    assert not stream().result(0).validated
    assert not finish(stream(), 1).validated
    assert finish(stream(), error=True).finish_reason == "balance"
    for case in ("orphan", "missing", "error", "ok"):
        s = stream()
        if case != "orphan":
            block(s, "assistant", "m", dict(type="tool_use", id="x", name="mcp__hub__read", input={}))
        if case != "missing":
            block(
                s,
                "user",
                "n",
                dict(type="tool_result", tool_use_id="x", content="out", is_error=case == "error"),
            )
        assert finish(s).validated == (case == "ok")


@pytest.mark.parametrize("name", ["Bash", "mcp__hub__write"])
def test_unapproved_tool_stops(name):
    s = stream()
    block(s, "assistant", "m", dict(type="tool_use", name=name, id="x"))
    assert s.stop_reason == "permission"


def test_missing_final_content_and_malformed_receipt_cannot_pass():
    s = stream()
    s.feed(json.dumps(dict(type="result", subtype="success", is_error=False)))
    assert not s.result(0).validated
    s = stream()
    block(s, "assistant", "m", dict(type="tool_use", name="mcp__hub__read", id="x", input={}))
    block(s, "user", "n", dict(type="tool_result", tool_use_id="x"))
    assert not finish(s).validated


def test_no_hidden_data_in_tool_event():
    s = stream()
    events = block(
        s,
        "user",
        "response",
        dict(
            type="tool_result",
            tool_use_id="x",
            content=[dict(type="thinking", thinking="private"), dict(type="text", text="visible")],
        ),
    )
    assert "visible" in str(events) and "private" not in str(events)


def test_auth_stderr_and_unknown_model_stop():
    s = stream()
    assert s.result(1, "authentication").finish_reason == "authentication"
    s.feed(json.dumps(dict(type="assistant", message=dict(model="wrong", content=[]))))
    assert s.stop_reason == "model_mismatch"


def test_generated_keys_are_not_replay_identities_across_attempts():
    keys = []
    for attempt in ("one", "two"):
        s = ClaudeStream(attempt, "model", (), set())
        s.feed(json.dumps(dict(type="system", subtype="init", session_id="s", model="model")))
        keys.append(block(s, "assistant", None, dict(type="text", text="same"))[0].source_key)
    assert keys[0] != keys[1]


@pytest.mark.parametrize(
    "initial,reply,sid,reason",
    [
        ("deepseek-flash[1m]", "deepseek-flash", "s", ""),
        ("deepseek-flash", "deepseek-flash", "s", "model_mismatch"),
        ("deepseek-flash[1m]", "deepseek-pro", "s", "model_mismatch"),
        ("deepseek-flash[1m]", "deepseek-flash", "other", "session_mismatch"),
    ],
)
def test_pinned_deepseek_reply_name(initial, reply, sid, reason):
    s = ClaudeStream("attempt", "deepseek-flash[1m]", (), set())
    s.feed(json.dumps(dict(type="system", subtype="init", session_id="s", model=initial)))
    if not s.stop_reason:
        s.feed(json.dumps(dict(type="assistant", session_id=sid, message=dict(model=reply, content="done"))))
    assert s.stop_reason == reason



def test_synthetic_diagnostic_never_counts_as_model_evidence():
    s = stream()
    event = dict(type="assistant", message={"model": "<synthetic>", "content": "authentication failed"})
    assert not s.feed(json.dumps(event))
    assert s.stop_reason == "authentication"
    assert not finish(s).validated
