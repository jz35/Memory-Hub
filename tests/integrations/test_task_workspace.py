"""Real Git operations in disposable repositories only."""

from contextlib import closing
from dataclasses import replace
import subprocess
import sys
from types import SimpleNamespace

import pytest

from memory_hub.collaboration_models import ExecutionPolicy, LeadRef, TaskSpec, RunResult, ReviewDecision
from memory_hub.integrations.collaboration_policy import digest, rules_digest
from memory_hub.integrations.task_workspace import TaskWorkspaceManager
from memory_hub.integrations.workspace_integration import WorkspaceIntegration
from memory_hub.storage.store import HubStore
from tests.storage.test_collaboration import grant, approved


def git(root, *args):
    return subprocess.run(
        [
            "git",
            "-c",
            "core.autocrlf=false",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=Fixture",
            "-c",
            "core.hooksPath=NUL",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "original"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    for name in ("a", "b", "文 件"):
        (root / name).write_bytes(b"old\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "fixture")
    paths = ("a", "b", "new", "extra", "文 件")
    with closing(HubStore(tmp_path / "hub.db")) as hub:
        p = hub.create_project("fixture", [str(root)])
        commands = (
            (
                "ok",
                (sys.executable, "-I", "-c", "import os; assert 'ANTHROPIC_AUTH_TOKEN' not in os.environ"),
            ),
            ("fail", (sys.executable, "-I", "-c", "raise SystemExit(7)")),
        )
        pol = ExecutionPolicy(
            str(root),
            ("fake",),
            "profile",
            "model",
            paths,
            ("ok", "fail"),
            rules_digest(root, paths),
            command_argv=commands,
        )
        c = hub.collaboration
        c.configure_project(p, pol, grant(p, "configure", 0, digest(pol)), 0)
        m = TaskWorkspaceManager(c, tmp_path / "managed")
        spec = TaskSpec("change", "test", "fake", paths, ("ok", "fail"), LeadRef("lead"), 1)
        r = SimpleNamespace(root=root, c=c, p=p, m=m, hub=hub, op=WorkspaceIntegration(m))

        def create(selected=()):
            t = approved(c, p, replace(spec, selected_untracked=selected))
            r.key = t["id"]
            assert c.claim_task(p, r.key, t["state_version"], "epoch")
            r.w = m.create_workspace(p, r.key)
            return r.w.path

        r.create = create
        yield r


def review(r):
    delta = r.m.collect_task_diff(r.w)
    a = r.c.start_attempt(r.p, r.key, "initial", 1, "epoch")
    t = r.c.finish_attempt(r.p, a["id"], RunResult(0, False, "success", delta.code_digest, 2, True), 1)
    d = ReviewDecision(a["id"], 1, delta.code_digest, "approved", "", ("test",))
    r.c.record_review(r.p, r.key, d, t["state_version"])
    return delta


def test_isolation(repo, monkeypatch):
    r = repo
    (r.root / "a").write_bytes(b"stage\n")
    git(r.root, "add", "a")
    (r.root / "b").write_bytes(b"uncommitted\n")
    (r.root / "extra").write_bytes(b"selected\n")
    (r.root / "private").write_bytes(b"ignored")
    (r.root / ".env").write_bytes(b"secret")
    index = (r.root / ".git/index").read_bytes()
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "not-for-commands")
    path = r.create(("extra",))
    assert path != r.root and git(path, "branch", "--show-current").startswith(b"mh/")
    assert (path / "a").read_bytes() == b"stage\n" and (path / "b").read_bytes() == b"uncommitted\n"
    assert (path / "extra").read_bytes() == b"selected\n"
    assert not (path / ".env").exists() and not (path / "private").exists()
    assert r.m.load(r.p, r.key) == r.w
    assert not r.m.collect_task_diff(r.w).changes
    assert r.m.prepare_environment(r.w, ["ok"])
    with pytest.raises(ValueError):
        r.m.prepare_environment(r.w, ["not-approved"])
    assert not r.m.prepare_environment(r.w, ["fail"])
    assert (r.root / ".git/index").read_bytes() == index
    assert git(r.root, "branch", "--show-current").strip() == b"main"


def test_reject_out_of_scope(repo):
    path = repo.create()
    (path / "forbidden").write_bytes(b"x")
    with pytest.raises(ValueError):
        repo.m.collect_task_diff(repo.w)


def test_capture_drift(repo):
    def change(point):
        if point == "captured":
            (repo.root / "b").write_bytes(b"concurrent")

    repo.m.fault = change
    with pytest.raises(ValueError, match="changed"):
        repo.create()


def test_reject_ignored_selection(repo):
    (repo.root / ".gitignore").write_text("extra\n")
    (repo.root / "extra").write_text("private")
    with pytest.raises(ValueError, match="ignored"):
        repo.create(("extra",))


def test_reject_unborn(repo):
    from memory_hub.integrations.task_workspace import inspect_checkout

    fresh = repo.root.parent / "unborn"
    fresh.mkdir()
    git(fresh, "init", "-q")
    with pytest.raises(ValueError):
        inspect_checkout(fresh)


def test_unselected_user_change_remains(repo):
    (repo.root / "b").unlink()
    path = repo.create()
    assert not (path / "b").exists()
    (path / "a").write_bytes(b"worker")
    review(repo)
    (repo.root / "b").write_bytes(b"restored")
    repo.op.apply_integration(repo.w, ["ok"])
    assert (repo.root / "b").read_bytes() == b"restored"


def test_exclude_tracked_secret(repo):
    (repo.root / ".env").write_bytes(b"secret")
    git(repo.root, "add", ".env")
    with pytest.raises(ValueError):
        repo.create()
