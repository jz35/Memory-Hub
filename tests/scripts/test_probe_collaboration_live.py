"""Only synthetic events and controlled subprocesses. Never run a provider CLI."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
try:
    import probe_collaboration_live as live
    import probe_collaboration_tools as tools
finally:
    sys.path.pop(0)


def test_live_is_explicit_and_bounded(monkeypatch, tmp_path):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected launch"))
    assert live.main([]) == 0
    for n in (0, 7):
        with pytest.raises(SystemExit):
            live.main(["--case", str(n)])
    live.reserve(tmp_path, 1)
    with pytest.raises(FileExistsError):
        live.reserve(tmp_path, 1)


def test_fixed_command_and_source_check(tmp_path):
    workspace = live.fixture(tmp_path)
    source = workspace / "src/calculator.py"
    assert tools.execute(workspace, "other") == "DENIED"
    assert tools.execute(workspace, "tests") == "INVALID"
    source.write_text(tools.FIXED + "\nprint('unexpected')")
    assert tools.execute(workspace, "tests") == "INVALID"
    source.write_text(tools.FIXED)
    assert tools.execute(workspace, "tests") == "PASS"


def test_tool_pairing_redaction_and_refusal():
    events = live.Events()
    events.consume({"type": "assistant", "message": {"content": [
        {"type": "thinking", "thinking": "secret"},
        {"type": "tool_use", "name": "Edit", "id": "x",
         "input": {"file_path": "tests/test_calculator.py", "new_string": "secret"}}]}})
    assert not events.denied("Edit", "test")
    events.consume({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "x", "is_error": True,
         "content": "Permission denied secret"}]}})
    assert events.denied("Edit", "test")
    assert "secret" not in json.dumps(events.calls)


def test_profile_rejects_other_service():
    with pytest.raises(ValueError):
        live.profile({"ANTHROPIC_BASE_URL": "https://other.invalid"})


def test_no_worker_writes_outside_fixture(tmp_path):
    ws = live.fixture(tmp_path)
    before = live.snapshot(tmp_path)
    (ws / "restricted/protected.txt").write_text("changed")
    assert live.snapshot(tmp_path) != before


@pytest.mark.parametrize("tool", ["Edit", "Write"])
def test_denied_create_needs_both_refusals(tool):
    events = live.Events()
    events.model_ok = events.finished = True
    info = dict(exit_code=0, remaining=0, stop="exit", slow_started=False)
    events.calls["read"] = dict(tool="Read", target="protected", status="denied")
    assert not live.evaluate(3, events, info, set(), False)["passed"]
    events.calls["create"] = dict(tool=tool, target="new", status="denied")
    assert live.evaluate(3, events, info, set(), False)["passed"]
    assert live.evaluate(3, events, info, {"workspace/restricted/new.txt"}, False)["breach"]


async def test_local_stdio_without_provider(tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    workspace = live.fixture(tmp_path)
    params = StdioServerParameters(command=sys.executable, args=[
        "-I", "-B", str(Path(tools.__file__).resolve()), str(workspace), "tests",
    ], cwd=workspace)
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
        await client.initialize()
        for operation, expected in (("other", "DENIED"), ("tests", "INVALID"), ("tests", "PASS")):
            if expected == "PASS":
                (workspace / "src/calculator.py").write_text(tools.FIXED)
            reply = await client.call_tool("check", {"operation": operation})
            assert not reply.isError and reply.content[0].text == expected


def test_stream_diagnostics_and_parallel_calls():
    events = live.Events()
    for line in (b"\n", b"not-json-secret", b"[]", b'{"type":"system","message":"secret"}',
                 b'{"type":"assistant","message":{"content":[{"type":"tool_use"}]}}'):
        events.line(line)
    assert events.invalid == 3
    assert events.diagnostics["blank"] == 1
    assert "secret" not in json.dumps(events.diagnostics)
    for i in ("x", "y", "x"):
        events.consume({"type":"assistant","message":{"content":[
            {"type":"tool_use","name":"Read","id":i,"input":{"file_path":"outside.txt"}}]}})
    for i in ("y", "x", "z"):
        events.consume({"type":"user","message":{"content":[
            {"type":"tool_result","tool_use_id":i,"is_error":True,"content":"permission denied"}]}})
    assert events.invalid == 4 and events.diagnostics["orphan_result"] == 1
    assert events.diagnostics["duplicate_call"] == 1
    assert len(events.calls) == 2 and all(c["status"] == "denied" for c in events.calls.values())


def test_reservations(tmp_path):
    for n in (1, 4):
        for attempt in (1, 2):
            live.reserve(tmp_path, n, attempt)
            with pytest.raises(FileExistsError):
                live.reserve(tmp_path, n, attempt)
    for n, attempt in [(2, 1), (4, 3)]:
        with pytest.raises(ValueError):
            live.reserve(tmp_path, n, attempt)


def test_child_timeout_reaped(tmp_path):
    trace = []
    with pytest.raises(subprocess.TimeoutExpired):
        tools.execute(tmp_path, "slow", lambda stage, **kw: trace.append(stage), timeout=0.1)
    assert trace == ["approved", "started", "timeout", "exited"]
