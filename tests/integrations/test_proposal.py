from types import SimpleNamespace
from unittest.mock import Mock
import json

import pytest

from memory_hub.integrations.runners import proposal


@pytest.mark.parametrize("name", ["cursor", "codex"])
@pytest.mark.parametrize("bad", [False, True, "readonly"])
def test_proposal(name, bad, monkeypatch):
    runner = proposal.ProposalRunner(name)
    monkeypatch.setattr(runner, "prepare", lambda root: (["test"], {}))
    edits = {"a": "new"}
    if bad:
        edits["other"] = "no"
    answer = json.dumps(dict(report="done", edits=edits))

    if bad == "readonly":
        answer = "report without an edit envelope"

    def invoke(cmd, root, env, prompt, collect, *args):
        if name == "cursor":
            assert (root / "task.json").is_file()
            collect(b"CScript \xb4\xed\xce\xf3\r\n")
            items = [dict(type="result", subtype="success", result=answer, session_id="abc")]
        else:
            assert b"original" in prompt
            items = [dict(type="thread.started", thread_id="abc"),
                     dict(type="item.completed", item=dict(type="agent_message", text=answer)),
                     dict(type="turn.completed")]
        collect(b"\n".join(json.dumps(i).encode() for i in items))
        return 0, ""

    monkeypatch.setattr(proposal, "run_process", invoke)
    run = Mock(handoff="{}", attempt_id="attempt", policy=SimpleNamespace(model="cli-default"))
    run.tools.paths = {"a"}
    run.tools.schema = {"read"} if bad == "readonly" else {"write"}
    run.tools.call.return_value = "original"
    if bad == "readonly":
        assert runner.start(run).validated
        assert run.emit.call_args.args[0].text == answer
        assert run.tools.call.call_count == 1
    elif bad:
        with pytest.raises(ValueError):
            runner.start(run)
        assert run.tools.call.call_count == 1
    else:
        assert runner.start(run).validated
        run.tools.call.assert_called_with("write", {"path": "a", "text": "new"})
        assert run.emit.call_args.args[0].kind == "result"


@pytest.mark.skipif(proposal.os.name != "nt", reason="Windows packaged app paths")
def test_windows_virtual_local_app_data(tmp_path, monkeypatch):
    from memory_hub.integrations.agent_runner import _codex_executable, _cursor_windows_launcher

    local = tmp_path / "AppData" / "Local"
    exe = local / "OpenAI" / "Codex" / "bin" / "version" / "codex.exe"
    launcher = local / "cursor-agent" / "cursor-agent.ps1"
    shell = tmp_path / "Windows" / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    for path in (exe, launcher, shell):
        path.parent.mkdir(parents=True)
        path.touch()
    env = dict(USERPROFILE=str(tmp_path), LOCALAPPDATA=str(tmp_path / "virtual"),
               SYSTEMROOT=str(tmp_path / "Windows"), PATH="")
    monkeypatch.setattr("memory_hub.integrations.agent_runner.shutil.which", lambda *a, **kw: None)
    assert _codex_executable(env) == str(exe)
    assert _cursor_windows_launcher(env)[-1] == str(launcher)


def test_runtime_home_is_provider_scoped(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "profile"))
    monkeypatch.setenv("CURSOR_API_KEY", "fake-cursor")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-codex")
    monkeypatch.setattr(proposal, "_command", lambda name, directory, env: [name])
    _, codex = proposal.ProposalRunner("codex").prepare(tmp_path)
    _, cursor = proposal.ProposalRunner("cursor").prepare(tmp_path)
    assert codex["CODEX_HOME"] == str(tmp_path / "profile")
    assert codex["CODEX_SQLITE_HOME"] == codex["CODEX_LOG_DIR"] == str(tmp_path)
    assert "CURSOR_API_KEY" not in codex
    assert "CODEX_HOME" not in cursor and "OPENAI_API_KEY" not in cursor

@pytest.mark.parametrize("bad_prefix", [False, True])
def test_cursor_diagnostic_preserves_strict_json(bad_prefix):
    from memory_hub.integrations.agent_runner import _result
    payload = json.dumps(dict(type="result", subtype="success", result="ok", session_id="one"))
    prefix = "CScript denied\r\n"
    if bad_prefix:
        with pytest.raises(ValueError):
            _result("cursor", prefix + payload + "\n" + payload)
        with pytest.raises(ValueError):
            _result("cursor", "CScript {}\n" + payload)
    else:
        assert _result("cursor", prefix + payload) == ("ok", "one")

def test_cursor_progress_before_report():
    assert proposal._readonly_report('Reading `a.txt`.{"report":"abc"}') == "abc"


@pytest.mark.parametrize("text", [
    '{"report":"a","report":"b"}', '{"report":42}', '{"report":"a"} trailing', '{"report":"a","edits":{}}',
    '{"report":"a"}{"report":"b"}', '[{"report":"a"}]', '{"report":',
    'x' * 513 + '{"report":"a"}',
])
def test_keep_ambiguous_report(text):
    assert proposal._readonly_report(text) == text


def test_cursor_edits_after_progress():
    text = 'Reading `a`.{"report":"done","edits":{"a":"new"}}'
    assert proposal._cursor_edits(text)["edits"] == {"a": "new"}


@pytest.mark.parametrize("text", [
    '{"report":"a","edits":{}} trailing',
    '{"report":"a","edits":{}}{"report":"b","edits":{}}',
    '{"report":"a","edits":{"a":"one","a":"two"}}',
    '{"report":"a","edits":{},"command":"bad"}',
    '[{"report":"a","edits":{}}]',
    'x' * 513 + '{"report":"a","edits":{}}',
])
def test_cursor_rejects_ambiguous_edits(text):
    with pytest.raises(ValueError):
        proposal._cursor_edits(text)
