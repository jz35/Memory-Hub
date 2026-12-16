import asyncio
from dataclasses import replace
import sys
from threading import Event
import pytest
from memory_hub.collaboration_models import ExecutionPolicy, TaskSpec, LeadRef, RunResult
from memory_hub.integrations.collaboration_loop import CollaborationLoop
from memory_hub.integrations.collaboration_policy import digest, rules_digest
from memory_hub.integrations.collaboration_worker import CollaborationWorker
from memory_hub.integrations.worker_runner import RunnerRegistry, RunnerCapabilities
from tests.integrations.test_task_workspace import git, repo  # noqa: F401
from tests.storage.test_collaboration import approved, grant, review


class Fake:
    def capabilities(self):
        return RunnerCapabilities("fake", True)

    def probe(self, policy):
        return self.capabilities()

    def start(self, run):
        run.bind("native", "model")
        run.tools.call("write", {"path": "a", "text": "first"})
        return RunResult(0, False, "success", "untrusted", 0, True)

    def resume(self, run, session):
        assert session == "native" and "issues" in run.handoff
        run.bind(session, "model")
        run.tools.call("write", {"path": "a", "text": "second"})
        return RunResult(0, False, "success", "untrusted", 0, True)


def setup(r, runner):
    spec = TaskSpec("change", "inspect", "fake", ("a",), (), LeadRef("lead"), 1)
    t = approved(r.c, r.p, spec)
    return CollaborationWorker(r.hub, r.m, RunnerRegistry(runner)), t["id"]


async def test_scheduler_waits_for_store_lock_without_blocking_event_loop(repo):  # noqa: F811
    worker, _ = setup(repo, Fake())
    acquired, release = Event(), Event()

    def hold_store():
        with repo.hub.lock:
            acquired.set()
            assert release.wait(5)

    holder = asyncio.create_task(asyncio.to_thread(hold_store))
    tick = None
    try:
        assert await asyncio.to_thread(acquired.wait, 5)
        tick = asyncio.create_task(worker.tick())
        await asyncio.sleep(0)
        assert not tick.done()
    finally:
        release.set()
        await holder
        if tick is not None:
            await tick
        await worker.stop()


async def test_rework_uses_bound_session_and_real_diff(repo):  # noqa: F811
    r = repo
    worker, k = setup(r, Fake())
    for expected in ("first", "second"):
        await worker.tick()
        await worker.drain()
        t = r.c.get_task(r.p, k)
        assert t["review_state"] == "pending", t
        w = r.m.load(r.p, k)
        assert t["code_digest"] == r.m.collect_task_diff(w).code_digest
        assert (w.path / "a").read_text() == expected
        assert (r.root / "a").read_bytes() == b"old\n"
        if expected == "first":
            review(r.c, r.p, t, "changes_requested")
    assert t["rework_count"] == 1
    await worker.stop()


@pytest.mark.parametrize("verdicts", [("approved",), ("changes_requested", "approved")])
async def test_automatic_codex_review_integrates_and_completes(repo, verdicts):  # noqa: F811
    source = repo.root / "calc.py"
    source.write_bytes(b"answer = 1\n")
    git(repo.root, "add", "calc.py")
    git(repo.root, "commit", "-qm", "calculator")
    paths = ("calc.py",)
    policy = ExecutionPolicy(str(repo.root), ("fake",), "profile", "model", paths, ("syntax",),
                             rules_digest(repo.root, paths),
                             command_argv=(("syntax", (sys.executable, "-I", "-S", "-m", "py_compile", "calc.py")),),
                             codex_auto_review=True)
    repo.c.configure_project(repo.p, policy, grant(repo.p, "configure", 1, digest(policy)), 1)
    spec = TaskSpec("change", "inspect", "fake", paths, ("syntax",), LeadRef("codex"), 2)
    key = approved(repo.c, repo.p, spec)["id"]

    class Writer(Fake):
        def start(self, run):
            run.bind("native", "model")
            run.tools.call("write", {"path":"calc.py", "text":"answer = 2\n"})
            return RunResult(0, False, "success", "", 0, True)

        def resume(self, run, session):
            assert session == "native"
            run.bind(session, "model")
            run.tools.call("write", {"path":"calc.py", "text":"answer = 3\n"})
            return RunResult(0, False, "success", "", 0, True)

    decisions = iter(verdicts)
    seen = []

    def reviewer(payload, cancel):
        assert payload["goal"] == "change" and "syntax" in payload["test"]
        assert '"kind":"syntax"' in payload["test"]
        assert '"behavior_validation":"not_run"' in payload["test"]
        seen.append(payload["diff"])
        return {"verdict":next(decisions), "findings":"检查本轮代码与验收要求"}

    worker = CollaborationWorker(repo.hub, repo.m, RunnerRegistry(Writer()))
    loop = CollaborationLoop(worker, reviewer=reviewer)
    try:
        for _ in verdicts:
            await worker.tick()
            await worker.drain()
            await asyncio.to_thread(loop.reviewer.step, loop.review_cancel)
        task = repo.c.get_task(repo.p, key)
        assert task["state"] == "completed", task
        assert task["integration_state"] == "applied_validated"
        assert len(seen) == len(verdicts) and "answer = 2" in seen[0]
        assert source.read_text().strip() == f"answer = {len(verdicts) + 1}"
        await asyncio.to_thread(loop.reviewer.step, loop.review_cancel)
        assert len(seen) == len(verdicts)
    finally:
        await worker.stop()


async def test_cancel_and_restart(repo):  # noqa: F811
    class Slow(Fake):
        def start(self, run):
            run.cancel.wait(8)
            return RunResult(0, False, "success", "late", 0, True)

    r = repo
    worker, k = setup(r, Slow())
    await worker.tick()
    async with asyncio.timeout(12):
        while r.c.get_task(r.p, k)["execution_state"] != "running":
            await asyncio.sleep(0.02)
        await worker.cancel(r.p, k)
        await worker.drain()
    t = r.c.get_task(r.p, k)
    assert t["state"] == "cancelled" and not t["occupied"] and not t["code_digest"]


async def test_recover_claim_never_relaunches(repo):  # noqa: F811
    r = repo
    worker, k = setup(r, Fake())
    t = r.c.get_task(r.p, k)
    assert r.c.claim_task(r.p, k, t["state_version"], "dead")
    await worker.recover()
    await worker.tick()
    await worker.drain()
    assert r.c.get_task(r.p, k)["column"] == "需要你"
    assert not r.c.has_workspace(k)


def test_lifespan_starts_and_joins_worker(tmp_path):
    from starlette.testclient import TestClient
    from memory_hub.config import HubConfig
    from memory_hub.api.app import create_app

    app = create_app(HubConfig.initialize(tmp_path / "data"))
    with TestClient(app, base_url="http://127.0.0.1:8765"):
        worker = app.app.state.runtime.collaboration_worker
        assert worker and not worker.loop.done()
    assert worker.loop.done() and not worker.jobs


@pytest.mark.parametrize("failure", ["permission", "timeout", "crash", "balance"])
async def test_failures_wait_without_retry(repo, failure):  # noqa: F811
    now = [0]

    class Broken(Fake):
        def start(self, run):
            if failure == "permission":
                run.tools.call("read", {"path": "b"})
            if failure == "timeout":
                now[0] += 1801
                run.tools.call("read", {"path": "a"})
            if failure == "crash":
                raise OSError("private")
            return RunResult(0, True, "balance", "", 1, False)

    r = repo
    worker, k = setup(r, Broken())
    worker.clock = lambda: now[0]
    await worker.tick()
    await worker.drain()
    await worker.tick()
    assert not worker.jobs
    t = r.c.get_task(r.p, k)
    assert t["column"] == "需要你" and t["occupied"]
    events = r.c.list_events(r.p, k)["items"]
    assert events[-1]["payload"]["reason"] == ("runner_error" if failure == "crash" else failure)
    if failure == "permission":
        assert events[-2]["kind"] == "diagnostic"
        assert events[-2]["payload"]["reason"] == "permission_operation"
    assert "private" not in str(events)


async def test_two_slots_and_non_resuming_runner(tmp_path):
    from contextlib import closing
    from threading import Event
    from memory_hub.storage.store import HubStore
    from memory_hub.integrations.task_workspace import TaskWorkspaceManager
    from memory_hub.integrations.collaboration_policy import digest
    from tests.storage.test_collaboration import setup_project, grant

    release = Event()

    class Other(Fake):
        def capabilities(self):
            return RunnerCapabilities("other", False)

        def start(self, run):
            release.wait(8)
            run.bind(run.attempt_id, "model")
            return RunResult(0, False, "success", "", 0, True)

    with closing(HubStore(tmp_path / "hub.db")) as hub:
        c = hub.collaboration
        worker = CollaborationWorker(
            hub, TaskWorkspaceManager(c, tmp_path / "managed"), RunnerRegistry(Fake(), Other())
        )
        tasks = []
        for i in range(3):
            p, pol = setup_project(hub, tmp_path / str(i))
            pol = replace(pol, allowed_runners=("other",))
            c.configure_project(p, pol, grant(p, "configure", 1, digest(pol)), 1)
            t = approved(c, p, TaskSpec("look", "read", "other", (), (), LeadRef("lead"), 2, readonly=True))
            tasks.append((p, t["id"]))
        await worker.tick()
        try:
            assert len(worker.jobs) == 2
            assert c.get_task(*tasks[2])["state"] == "authorized"
        finally:
            release.set()
            await worker.drain()
        review(c, tasks[0][0], c.get_task(*tasks[0]), "changes_requested")
        await worker.tick()
        await worker.drain()
        assert all(c.get_task(*task)["review_state"] == "pending" for task in tasks)
        assert c.get_task(*tasks[0])["rework_count"] == 1
        await worker.stop()


async def test_unconfirmed_process_keeps_slot_until_exit(repo, monkeypatch):  # noqa: F811
    from memory_hub.integrations import collaboration_worker

    r = repo
    worker, k = setup(r, Fake())
    t = r.c.get_task(r.p, k)
    r.c.claim_task(r.p, k, t["state_version"], "old")
    w = r.m.create_workspace(r.p, k)
    a = r.c.begin_execution(r.p, k, "old", 1, w.id)
    r.c.record_process(r.p, k, a["id"], 1234, "earlier")
    r.c.heartbeat(a["id"], 12)
    monkeypatch.setattr(collaboration_worker, "process_identity", lambda pid: "earlier")
    await worker.recover()
    assert r.c.get_task(r.p, k)["wait_reason"] == "process_unconfirmed"
    monkeypatch.setattr(collaboration_worker, "process_identity", lambda pid: "reused")
    await worker.tick()
    t = r.c.get_task(r.p, k)
    assert t["execution_state"] == "error" and t["execution_seconds"] == 12
    assert t["occupied"] and not worker.jobs


async def test_start_does_not_execute_restored_queue(repo):  # noqa: F811
    worker, k = setup(repo, Fake())
    await worker.start()
    try:
        await worker.tick()
        t = repo.c.get_task(repo.p, k)
        assert t["column"] == "需要你" and not repo.c.has_workspace(k)
    finally:
        await worker.stop()
