import sys
from dataclasses import replace
import pytest
from memory_hub.collaboration_models import (
    ExecutionPolicy,
    TaskSpec,
    LeadRef,
    ReviewDecision,
    RunResult,
    RunnerEvent,
)
from memory_hub.integrations.collaboration_loop import CollaborationLoop
from memory_hub.integrations.collaboration_policy import digest, rules_digest
from memory_hub.integrations.worker_runner import RunnerRegistry
from memory_hub.integrations.collaboration_worker import CollaborationWorker
from tests.integrations.test_task_workspace import repo  # noqa: F401
from tests.integrations.test_collaboration_worker import Fake
from tests.storage.test_collaboration import approved, grant


class Writer(Fake):
    def start(self, run):
        run.bind("session", "model")
        run.emit(RunnerEvent(run.attempt_id, "answer-" + run.attempt_id, 1, "assistant", "ready"))
        run.tools.call(
            "write", {"path": "demo.py", "text": "x = 1\n" if "issues" not in run.handoff else "x = 2\n"}
        )
        return RunResult(0, False, "success", "", 0, True)

    def resume(self, run, session):
        assert session == "session"
        return self.start(run)


def setup(r):
    paths = ("demo.py",)
    policy = ExecutionPolicy(
        str(r.root),
        ("fake",),
        "profile",
        "model",
        paths,
        ("syntax",),
        rules_digest(r.root, paths),
        command_argv=(("syntax", (sys.executable, "-I", "-S", "-m", "py_compile", "demo.py")),),
    )
    r.c.configure_project(r.p, policy, grant(r.p, "configure", 1, digest(policy)), 1)
    spec = TaskSpec("add", "compile", "fake", paths, ("syntax",), LeadRef("cursor"), 2)
    t = approved(r.c, r.p, spec)
    worker = CollaborationWorker(r.hub, r.m, RunnerRegistry(Writer()))
    return CollaborationLoop(worker), t["id"]


@pytest.mark.parametrize("conflict", [False, True])
async def test_review_rework_integration(repo, conflict):  # noqa: F811
    r = repo
    loop, k = setup(r)
    for verdict in ("changes_requested", "approved"):
        await loop.worker.tick()
        await loop.worker.drain()
        t = loop.detail(r.p, k)
        assert t["review_state"] == "pending", t
        assert "1 个文件" in t["resume_summary"]
        ref = t["evidence_refs"]["diff"]
        assert "demo.py" in r.c.read_evidence(r.p, k, ref)["text"]
        d = ReviewDecision(t["attempt_id"], 1, t["code_digest"], verdict, "issues", (ref,))
        with pytest.raises(ValueError):
            await loop.review(r.p, k, replace(d, code_digest="old"), t["state_version"])
        if conflict and verdict == "approved":
            (r.root / "demo.py").write_text("user")
        result = await loop.review(r.p, k, d, t["state_version"])
        assert (await loop.review(r.p, k, d, t["state_version"]))["state_version"] == result["state_version"]
    path = r.root / "demo.py"
    if conflict:
        assert result["wait_reason"] == "patch_confirmation" and path.read_text() == "user"
        assert loop.patch(r.p, k).read_bytes()
        v = result["state_version"]
        iid = result["integration_id"]
        with pytest.raises(ValueError):
            await loop.accept_patch(r.p, k, v, grant(r.p, "patch", v, iid))
        path.write_bytes(b"x = 2\n")
        checked = await loop.accept_patch(r.p, k, v, grant(r.p, "patch", v, iid))
        assert checked["integration_state"] == "applied_validated"
        done = await loop.confirm(r.p, k, iid, checked["code_digest"], "verified", checked["state_version"])
        assert done["state"] == "completed"
        return
    assert result["integration_state"] == "applied_validated" and result["state"] != "completed"
    assert path.read_text() == "x = 2\n"
    args = (r.p, k, result["integration_id"], result["code_digest"], "verified", result["state_version"])
    path.write_text("edited")
    with pytest.raises(ValueError):
        await loop.confirm(*args)
    assert r.c.get_task(r.p, k)["state"] != "completed"


@pytest.mark.parametrize("stage", ["before_write", "applied", "validation"])
async def test_stop_or_failed_validation_never_completes(repo, stage):  # noqa: F811
    r = repo
    loop, k = setup(r)
    await loop.worker.tick()
    await loop.worker.drain()
    t = loop.detail(r.p, k)

    def interrupt(point):
        if stage == point:
            current = r.c.get_task(r.p, k)
            r.c.request_cancel(r.p, k, current["state_version"])

    r.m.fault = interrupt
    if stage == "validation":
        loop.integration.validator = lambda *_: False
    d = ReviewDecision(t["attempt_id"], 1, t["code_digest"], "approved", "ok", (t["evidence_refs"]["diff"],))
    result = await loop.review(r.p, k, d, t["state_version"])
    assert (r.root / "demo.py").exists() == (stage != "before_write")
    if stage == "validation":
        assert result["review_state"] == "invalidated" and result["wait_reason"] == "integration_failed"
    else:
        assert result["state"] == "cancelled" and not result["occupied"]
    with pytest.raises(ValueError):
        await loop.confirm(
            r.p, k, result["integration_id"], result["code_digest"], "done", result["state_version"]
        )


async def test_same_workspace_two_reworks_then_wait(repo):  # noqa: F811
    r = repo
    loop, k = setup(r)
    workspaces = set()
    for i in range(3):
        await loop.worker.tick()
        await loop.worker.drain()
        t = loop.detail(r.p, k)
        assert t["review_state"] == "pending" and t["rework_count"] == i
        workspaces.add(r.m.load(r.p, k).id)
        d = ReviewDecision(
            t["attempt_id"], 1, t["code_digest"], "changes_requested", "issues", (t["evidence_refs"]["test"],)
        )
        result = await loop.review(r.p, k, d, t["state_version"])
    await loop.worker.tick()
    assert result["wait_reason"] == "rework_limit" and not loop.worker.jobs
    assert len(workspaces) == 1 and not (r.root / "demo.py").exists()
    assert r.c.read_evidence(r.p, k, t["evidence_refs"]["diff"])["text"]


async def test_concurrent_edit_after_plan_releases_reservation_on_cancel(repo):  # noqa: F811
    r = repo
    loop, k = setup(r)
    await loop.worker.tick()
    await loop.worker.drain()
    t = loop.detail(r.p, k)

    def edit(point):
        if point == "before_write":
            (r.root / "demo.py").write_text("user")

    r.m.fault = edit
    d = ReviewDecision(t["attempt_id"], 1, t["code_digest"], "approved", "ok", (t["evidence_refs"]["diff"],))
    failed = await loop.review(r.p, k, d, t["state_version"])
    assert (r.root / "demo.py").read_text() == "user"
    assert failed["wait_reason"] == "integration_failed"
    assert failed["integration_state"] == "needs_verification"
    assert not r.c.request_cancel(r.p, k, failed["state_version"])["occupied"]
