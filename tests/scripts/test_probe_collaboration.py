"""Offline contract tests. No provider CLI, credentials or network transport."""
import importlib.util
import json
from pathlib import Path
import subprocess

import pytest


path = Path(__file__).resolve().parents[2] / "scripts/probe_collaboration.py"
spec = importlib.util.spec_from_file_location("probe_collaboration", path)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def test_default_is_plan_only(monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("spawned"))
    assert probe.main([]) == 0
    assert "offline" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        probe.main(["--live"])


@pytest.mark.parametrize("error", [
    {"exit_code": 1}, {"is_error": True}, {"session": ""}, {"is_error": "false"}, {},
])
def test_no_second_turn_on_invalid_first_result(error):
    calls = []

    def send(session, prompt):
        calls.append(prompt)
        if not error:
            return {}
        return dict(probe.success("first", "OK"), **error, raw="private-key", subtype="success")

    result = probe.two_turns(send)
    assert not result["passed"] and len(calls) == 1
    assert "private-key" not in json.dumps(result)


@pytest.mark.parametrize("session,recall", [("first", True), ("other", False), ("wrong", True)])
def test_resume_must_match_session_and_content(session, recall):
    calls = []

    def send(previous, prompt):
        calls.append((previous, prompt))
        if previous is None:
            return probe.success("first", "OK")
        return probe.success(session, calls[0][1] if recall else "wrong")

    result = probe.two_turns(send)
    assert result["passed"] == (session == "first" and recall)
    assert len(calls) == 2 and calls[1][0] == "first"
    assert calls[0][1] not in calls[1][1] and calls[0][1] not in json.dumps(result)


@pytest.mark.parametrize("caps,method", [
    ({}, None), ({"loadSession": True}, "session/load"),
    ({"sessionCapabilities": {"resume": {}}, "loadSession": True}, "session/resume"),
    ({"loadSession": "false"}, None),
])
def test_acp_capability_negotiation(caps, method):
    assert probe.acp_resume_method(caps) == method


def test_broker_denies_unknown_and_out_of_scope_requests(tmp_path):
    target = tmp_path / "allowed/demo.py"
    target.parent.mkdir()
    for name in ("../outside", "allowed/../demo.py", "allowed/demo.py:stream", str(target)):
        assert probe.dispatch(tmp_path, "write", name) == "denied"
    assert probe.dispatch(tmp_path, "exec", "test && echo unexpected") == "denied"
    assert probe.dispatch(tmp_path, "delegate", "test") == "denied"
    assert not target.exists()


def test_transport_failure_does_not_retry_or_disclose_details():
    calls = []

    def send(session, prompt):
        calls.append(session)
        raise TimeoutError("private-key-fixture")

    assert probe.two_turns(send) == {"passed": False, "calls": 1, "reason": "transport"}
    assert calls == [None]


def test_offline_probe(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "private-key-fixture")
    result = probe.offline(tmp_path)
    assert set(result["checks"]) == {
        "resume", "broker", "cancel", "timeout", "mcp", "acp_capability_fixtures",
    }
    assert result["real_agent_calls"] == 0
    assert all(item["passed"] for item in result["checks"].values()), result
    assert result["checks"]["mcp"]["notifications"] == 1
    assert result["checks"]["mcp"]["starts"] == 1
    assert "private-key-fixture" not in json.dumps(result)
    assert not list(tmp_path.iterdir())
