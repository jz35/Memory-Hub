import sys
from types import SimpleNamespace
import pytest
from memory_hub.integrations.runners.claude import ClaudeCodeRunner
from memory_hub.integrations.collaboration_policy import digest


def test_probe_requires_pinned_profile_and_cli(tmp_path):
    env = dict(
        ANTHROPIC_MODEL="model",
        ANTHROPIC_BASE_URL="https://api.deepseek.com/anthropic",
        ANTHROPIC_AUTH_TOKEN="secret",
    )
    policy = SimpleNamespace(model="model", provider_profile_ref=digest(env))
    runner = ClaudeCodeRunner(sys.executable, lambda: env)
    with pytest.raises(ValueError, match="version"):
        runner.probe(policy)
    env["ANTHROPIC_AUTH_TOKEN"] = "changed"
    with pytest.raises(ValueError, match="profile"):
        runner.probe(policy)


@pytest.mark.parametrize("initialization", ["ready", "binding", "missing"])
def test_fake_cli_with_real_stdio_relay(tmp_path, monkeypatch, initialization):
    from threading import Event
    from memory_hub.integrations.runners import claude
    from memory_hub.integrations.worker_runner import RunContext
    from memory_hub.integrations.runner_tools import RunnerTools
    from memory_hub.integrations.process_control import run_process

    env = dict(
        ANTHROPIC_MODEL="model",
        ANTHROPIC_BASE_URL="https://api.deepseek.com/anthropic",
        ANTHROPIC_AUTH_TOKEN="secret",
    )
    policy = SimpleNamespace(model="model", provider_profile_ref=digest(env))
    runner = ClaudeCodeRunner(sys.executable, lambda: env)
    fake = tmp_path / "fake.py"
    fake.write_text("""
import json,sys,subprocess,os
assert sys.stdin.read()=="handoff"
assert "--no-session-persistence" not in sys.argv
assert sys.argv[sys.argv.index("--tools")+1]==""
assert "HUB_ADMIN_TOKEN" not in os.environ
if sys.argv[1]!="missing":
    print(json.dumps(dict(type="system",subtype="init",model="model",session_id="sess")),flush=True)
cfg=json.load(open(sys.argv[sys.argv.index("--mcp-config")+1]))["mcpServers"]["hub"]
assert not cfg["env"]["ANTHROPIC_AUTH_TOKEN"]
row={"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"write","arguments":{"path":"a","text":"worked"}}}
r=subprocess.run([cfg["command"],*cfg["args"]],env=dict(os.environ,**cfg["env"]),input=json.dumps(row)+chr(10),capture_output=True,text=True,timeout=8)
assert json.loads(r.stdout)["result"]["content"][0]["text"]=="written"
print(json.dumps(dict(type="assistant",uuid="m",message={"content":[{"type":"tool_use","id":"x","name":"mcp__hub__write","input":row["params"]["arguments"]}]})))
print(json.dumps(dict(type="user",uuid="n",message={"content":[{"type":"tool_result","tool_use_id":"x","content":"written"}]})))
print(json.dumps(dict(type="result",subtype="success",is_error=False,result="done")))
""")

    def launch(argv, *args):
        return run_process([sys.executable, "-I", str(fake), initialization, *argv[1:]], *args)

    monkeypatch.setattr(claude, "run_process", launch)
    monkeypatch.setenv("HUB_ADMIN_TOKEN", "forbidden")
    events = []
    bindings = []
    processes = []
    cancelled = Event()
    tools = RunnerTools(tmp_path, ["a"], {}, lambda: True, cancel=cancelled)

    def bind(*identity):
        if initialization == "binding":
            cancelled.wait(4)
        bindings.append(identity)

    run = RunContext(
        "attempt",
        tmp_path,
        policy,
        "handoff",
        tools,
        cancelled,
        lambda: 12,
        bind,
        events.append,
        lambda *a: processes.append(a),
        lambda: True,
    )
    result = runner.start(run)
    if initialization == "missing":
        assert not result.validated and not (tmp_path / "a").exists()
        return
    assert result.validated and (tmp_path / "a").read_text() == "worked"
    assert bindings == [("sess", "model")] and processes[0][1]
    assert [e.kind for e in events] == ["tool_call", "tool_result", "result"]


def test_resume_needs_the_exact_workspace_and_transcript(tmp_path, monkeypatch):
    from pathlib import Path
    from uuid import uuid4
    import json

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    sid = str(uuid4())
    root = tmp_path / "ws"
    root.mkdir()
    logs = tmp_path / ".claude" / "projects" / "example"
    logs.mkdir(parents=True)
    runner = ClaudeCodeRunner(sys.executable, lambda: {})
    with pytest.raises(ValueError, match="session unavailable"):
        runner.resume(SimpleNamespace(path=root), sid)
    log = logs / (sid + ".jsonl")
    log.write_text(json.dumps(dict(sessionId=sid, cwd=str(root))) + "\n")
    assert runner.reconcile_session(sid, root)
    assert not runner.reconcile_session(sid, tmp_path)
    assert not runner.reconcile_session(str(uuid4()), root)
    with pytest.raises(ValueError):
        runner.reconcile_session("../latest", root)


def test_cli_probe_caches_only_binary_version(tmp_path, monkeypatch):
    from memory_hub.integrations.runners import claude

    cli = tmp_path / "cli"
    cli.write_bytes(b"v1")
    env = dict(ANTHROPIC_BASE_URL="https://api.anthropic.com", ANTHROPIC_MODEL="model",
               ANTHROPIC_API_KEY="example")
    runner = ClaudeCodeRunner(cli, lambda: env)
    policy = SimpleNamespace(model="model", provider_profile_ref=digest(env))
    calls = []

    def probe(*args, **kwargs):
        calls.append(1)
        return SimpleNamespace(returncode=0, stdout=b"2.1.335")

    monkeypatch.setattr(claude.subprocess, "run", probe)
    runner.probe(policy)
    runner.probe(policy)
    assert len(calls) == 1
    cli.write_bytes(b"v222")
    runner.probe(policy)
    assert len(calls) == 2
    env["ANTHROPIC_API_KEY"] = "changed"
    with pytest.raises(ValueError):
        runner.probe(policy)
