import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from time import monotonic, sleep

import psutil
import pytest

from memory_hub.integrations.agent_runner import RunCancelled, _command, _run_command
from memory_hub.integrations.agent_worker import AgentWorker
from memory_hub.storage import migrations
from memory_hub.storage.store import HubStore


@pytest.mark.skipif(os.name != "nt", reason="uses the official Windows installer layout")
def test_cursor_windows_launcher_uses_isolated_ask_and_existing_login(tmp_path):
    local = tmp_path / "LocalAppData"
    system = tmp_path / "Windows"
    programs = tmp_path / "Program Files"
    launcher = local / "cursor-agent" / "cursor-agent.ps1"
    host = system / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    git = programs / "Git" / "bin" / "bash.exe"
    for path in (launcher, host, git):
        path.parent.mkdir(parents=True)
        path.touch()
    env = {"LOCALAPPDATA": str(local), "SYSTEMROOT": str(system), "PROGRAMFILES": str(programs)}
    command = _command("cursor", tmp_path, env)
    assert command[:6] == [str(host), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(launcher)]
    assert command[6:-1] == ["--trust", "--mode=ask", "--print", "--output-format", "json"]
    assert command[-1].startswith("Read task.json")
    assert "--sandbox" not in command and "CURSOR_API_KEY" not in env
    assert env["PATH"].split(os.pathsep)[0] == str(git.parent)
    config = json.loads((tmp_path / "cursor" / "cli-config.json").read_text(encoding="utf-8"))
    assert env["CURSOR_CONFIG_DIR"] == str(tmp_path / "cursor")
    assert config["permissions"] == {"allow": [], "deny": ["Shell(*)", "Write(**)"]}
    assert config["sandbox"]["readBoundary"] == "workspace"


@pytest.mark.skipif(os.name != "nt", reason="uses the official Windows installer layout")
def test_cursor_windows_rejects_missing_launcher(tmp_path, monkeypatch):
    monkeypatch.setattr("memory_hub.integrations.agent_runner.shutil.which", lambda *_, **__: None)
    with pytest.raises(RuntimeError, match="official Cursor CLI is unavailable"):
        _command("cursor", tmp_path, {"LOCALAPPDATA": str(tmp_path), "PATH": ""})


def test_upgrade_preserves_handoffs_and_recovers_unfinished_runs(tmp_path, monkeypatch):
    path = tmp_path / "hub.sqlite3"
    with monkeypatch.context() as legacy_schema:
        legacy_schema.setattr(migrations, "SCHEMA_VERSION", 9)
        with closing(HubStore(path)) as hub:
            project = hub.create_project("One", [str(tmp_path)])
            handoff = hub.create_handoff(project, "Review", "", [], [], "codex")["id"]
    with closing(HubStore(path)) as hub:
        assert hub.db.execute("PRAGMA user_version").fetchone()[0] == migrations.SCHEMA_VERSION
        assert hub.get_handoff(handoff)["title"] == "Review"
        assert len(list(tmp_path.glob("pre-v10-*.sqlite3"))) == 1
        queued, _ = hub.agent_runs.create(project, handoff, str(tmp_path), "queued")
        running, _ = hub.agent_runs.create(project, handoff, str(tmp_path), "running")
        assert hub.agent_runs.claim(running["id"])
        hub.agent_runs.record_snapshot(running["id"], "snapshot")
    with closing(HubStore(path)) as hub:
        worker = AgentWorker(hub)
        try:
            for row in (queued, running):
                assert hub.agent_runs.get(project, row["id"])["status"] == "interrupted"
            assert hub.agent_runs.get(project, running["id"])["snapshot_id"] == "snapshot"
            assert hub.get_handoff(handoff)["status"] == "open"
        finally:
            worker.close()


def test_worker_deduplicates_cancels_retries_and_persists_result(tmp_path, monkeypatch):
    entered = Event()
    timed_out = Event()

    def run(handoff, root, *, cancel, on_snapshot):
        on_snapshot("fixture-snapshot")
        if not entered.is_set():
            entered.set()
            assert cancel.wait(5)
            raise RunCancelled()
        if not timed_out.is_set():
            timed_out.set()
            raise TimeoutError("fixture timed out")
        return {"answer": "result", "snapshot_id": "fixture-snapshot"}

    monkeypatch.setattr("memory_hub.integrations.agent_worker.run_handoff", run)
    path = tmp_path / "hub.sqlite3"
    with closing(HubStore(path)) as hub:
        project = hub.create_project("One", [str(tmp_path)])
        handoff = hub.create_handoff(project, "Review", "", [], [], "codex")["id"]
        monkeypatch.setenv("MEMORY_HUB_AGENT_PROJECTS", project)
        worker = AgentWorker(hub)
        try:
            started = worker.start(handoff, str(tmp_path), "request")
            run_id = started["id"]
            assert entered.wait(5)
            assert worker.start(handoff, str(tmp_path), "request")["id"] == run_id
            assert worker.cancel(project, run_id)["cancel_requested"]
            assert _terminal(hub, project, run_id)["status"] == "cancelled"
            assert hub.get_handoff(handoff)["status"] == "open"
            retried = worker.retry(project, run_id, "retry")
            assert retried["id"] != run_id and retried["retry_of"] == run_id
            assert _terminal(hub, project, retried["id"])["status"] == "timed_out"
            assert hub.get_handoff(handoff)["status"] == "open"
            retried = worker.retry(project, retried["id"], "retry-after-timeout")
            finished = _terminal(hub, project, retried["id"])
            assert finished["status"] == "succeeded"
            assert finished["snapshot_id"] == "fixture-snapshot"
            assert hub.get_handoff(handoff)["status"] == "accepted"
        finally:
            worker.close()
    with closing(HubStore(path)) as hub:
        assert hub.agent_runs.get(project, retried["id"])["result"]["answer"] == "result"


def _terminal(hub, project, run_id):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        row = hub.agent_runs.get(project, run_id)
        if row["status"] not in ("queued", "running"):
            return row
        sleep(0.02)
    pytest.fail("execution did not reach a terminal state")


def test_retry_uses_selected_mapped_directory_and_preserves_original_run(tmp_path, monkeypatch):
    from pathlib import Path

    entered_roots = []

    def run(handoff, root, *, cancel, on_snapshot):
        entered_roots.append(root)
        if len(entered_roots) == 1:
            raise TimeoutError("first attempt timed out")
        return {"answer": "done"}

    monkeypatch.setattr("memory_hub.integrations.agent_worker.run_handoff", run)
    first, second, outside = (tmp_path / name for name in ("first", "second", "outside"))
    for directory in (first, second, outside):
        directory.mkdir()
    with closing(HubStore(tmp_path / "hub.sqlite3")) as hub:
        project = hub.create_project("Multi-directory", [str(first), str(second)])
        other = hub.create_project("Other", [str(outside)])
        handoff = hub.create_handoff(project, "Review", "", [], [], "codex")["id"]
        monkeypatch.setenv("MEMORY_HUB_AGENT_PROJECTS", f"{project},{other}")
        worker = AgentWorker(hub)
        try:
            original = worker.start(handoff, str(first), "first")["id"]
            assert _terminal(hub, project, original)["status"] == "timed_out"
            with pytest.raises(ValueError, match="different project"):
                worker.retry(project, original, "forbidden", project_path=str(outside))
            retried = worker.retry(project, original, "second", project_path=str(second))
            assert _terminal(hub, project, retried["id"])["status"] == "succeeded"
            assert retried["retry_of"] == original
            assert Path(retried["project_path"]) == second.resolve()
            assert Path(hub.agent_runs.get(project, original)["project_path"]) == first.resolve()
            assert entered_roots == [first.resolve(), second.resolve()]
        finally:
            worker.close()


def test_cancel_and_completion_leave_one_terminal_state(tmp_path):
    with closing(HubStore(tmp_path / "hub.sqlite3")) as hub:
        project = hub.create_project("One", [str(tmp_path)])
        handoff = hub.create_handoff(project, "Review", "", [], [], "codex")["id"]
        row, _ = hub.agent_runs.create(project, handoff, str(tmp_path), "race")
        run_id = row["id"]
        assert hub.agent_runs.claim(run_id)
        with ThreadPoolExecutor(max_workers=2) as pool:
            cancel = pool.submit(hub.agent_runs.cancel, project, run_id)
            finish = pool.submit(hub.agent_runs.finish, run_id, "succeeded", result={"answer": "done"})
            cancel.result()
            assert finish.result()
        final = hub.agent_runs.get(project, run_id)
        assert final["status"] in {"succeeded", "cancelled"}
        assert bool(final["result"]) == (final["status"] == "succeeded")
        assert not hub.agent_runs.finish(run_id, "failed", error="late result")


@pytest.mark.parametrize("stop", ["cancel", "timeout"])
def test_runner_reaps_child_process_tree(tmp_path, stop):
    marker = tmp_path / "child.pid"
    command = [
        sys.executable, "-c",
        "import pathlib, subprocess, sys, time;"
        "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
        "pathlib.Path(sys.argv[1]).write_text(str(p.pid));time.sleep(60)",
        str(marker),
    ]
    cancel = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(_run_command, command, tmp_path, os.environ.copy(), "", cancel, 4)
        deadline = monotonic() + 3
        while not marker.exists() and not result.done() and monotonic() < deadline:
            sleep(0.02)
        if result.done() and not marker.exists():
            result.result()
        child = int(marker.read_text())
        if stop == "cancel":
            cancel.set()
        with pytest.raises(RunCancelled if stop == "cancel" else TimeoutError):
            result.result(timeout=8)
    deadline = monotonic() + 5
    while psutil.pid_exists(child) and monotonic() < deadline:
        try:
            if psutil.Process(child).status() == psutil.STATUS_ZOMBIE:
                break
        except psutil.NoSuchProcess:
            break
        sleep(0.02)
    else:
        assert not psutil.pid_exists(child)
