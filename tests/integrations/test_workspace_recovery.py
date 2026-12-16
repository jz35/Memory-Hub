from datetime import datetime, timedelta, timezone
import pytest
from .test_task_workspace import repo, review  # noqa: F401
from memory_hub.integrations.workspace_recovery import WorkspaceRecovery
from memory_hub.integrations.task_workspace import TaskWorkspaceManager
from memory_hub.integrations.workspace_integration import WorkspaceIntegration
from memory_hub.storage.store import HubStore


@pytest.mark.parametrize(
    ("point", "expected"), [("planned", "before"), ("written", "mixed"), ("applied", "after")]
)
def test_recovery(repo, point, expected, request):  # noqa: F811
    r = repo
    path = r.create()
    for name in ("a", "b"):
        (path / name).write_bytes(b"worker")
    review(r)

    def crash(where):
        if where == point:
            raise RuntimeError("power loss")

    r.m.fault = crash
    with pytest.raises(RuntimeError, match="power loss"):
        r.op.apply_integration(r.w, ["ok"])
    r.hub.close()
    reopened = HubStore(r.hub.path)
    request.addfinalizer(reopened.close)
    r.m = TaskWorkspaceManager(reopened.collaboration, r.m.base)
    r.op = WorkspaceIntegration(r.m)
    r.w = r.m.load(r.p, r.key)
    recovery = WorkspaceRecovery(r.m)
    assert recovery.reconcile_integration(r.w) == expected
    if expected == "after":
        stamp = (r.root / "a").stat().st_mtime_ns
        assert r.op.verify_integration(r.w).status == "applied_validated"
        assert (r.root / "a").stat().st_mtime_ns == stamp
        with pytest.raises(ValueError):
            r.op.verify_integration(r.w)
    elif expected == "before":
        assert r.op.resume_integration(r.w).status == "applied_validated"
    else:
        with pytest.raises(ValueError):
            r.op.resume_integration(r.w)
    (r.root / "a").write_bytes(b"user")
    assert recovery.reconcile_integration(r.w) == "other"
    assert (r.root / "a").read_bytes() == b"user"


def test_cleanup(repo):  # noqa: F811
    r = repo
    path = r.create()
    (path / "a").write_bytes(b"done")
    delta = review(r)
    r.op.apply_integration(r.w, ["ok"])
    t = r.c.get_task(r.p, r.key)
    r.c.mark_feedback_complete(r.p, r.key, delta.code_digest, "feedback", t["state_version"])
    recovery = WorkspaceRecovery(r.m)
    now = datetime.now(timezone.utc)
    later = now + timedelta(days=8)
    assert not recovery.inspect_retention(r.w, now)
    assert not WorkspaceRecovery(r.m, lambda wid: True).inspect_retention(r.w, later)
    assert recovery.inspect_retention(r.w, later)
    (path / "unexpected").write_bytes(b"user")
    assert not recovery.inspect_retention(r.w, later)
    (path / "unexpected").unlink()
    recovery.cleanup_workspace(r.w, later)
    assert not path.exists() and (r.root / "a").read_bytes() == b"done"
