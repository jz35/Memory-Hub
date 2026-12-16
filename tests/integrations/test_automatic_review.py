import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace
import json

import pytest

from memory_hub.collaboration_models import LeadRef, TaskSpec, RunnerEvent
from memory_hub.integrations.collaboration_loop import CollaborationLoop
from memory_hub.integrations.process_control import check_progress
from memory_hub.integrations.review_queue import claim
from memory_hub.integrations.review_evidence import review_inputs
from memory_hub.storage.store import HubStore
from tests.storage.test_collaboration import setup_project, approved, start, result

OK = {"verdict": "approved", "findings": "符合验收条件"}


def prepare(hub, root, report="可见报告"):
    c = hub.collaboration
    p, _ = setup_project(hub, root, codex_auto_review=True)
    spec = TaskSpec("inspect", "report", "fake", ("src/a.py",), (), LeadRef("codex"), 1, readonly=True)
    t = approved(c, p, spec)
    a = start(c, p, t)["id"]
    key = t["id"]
    if report:
        c.runner_event(p, key, RunnerEvent(a, "final", 1, "result", report))
    c.artifact(
        p, key, a, "test", json.dumps(dict(code_digest="abc", validation="no_commands", passed_operations=[]))
    )
    c.finish_attempt(p, a, result(), 1)
    return p, key


@pytest.fixture
def hub(tmp_path):
    with_store = HubStore(tmp_path / "test.db")
    yield with_store
    with_store.close()


def make(hub, reviewer):
    worker = SimpleNamespace(c=hub.collaboration, manager=SimpleNamespace(c=hub.collaboration), wake=Event())
    return CollaborationLoop(worker, reviewer=reviewer)


@pytest.mark.parametrize("size", [29999, 30000, 30001, 65000])
def test_full_report(hub, tmp_path, size):
    scope = prepare(hub, tmp_path / "repo", "中" * size)
    calls = []

    def reviewer(payload, cancel):
        calls.append(payload)
        return OK

    loop = make(hub, reviewer)
    loop.reviewer.step(Event())
    assert "".join(x.get("report", "") for x in calls) == "中" * size
    if size > 48000:
        assert calls[-1]["stage"] == "cross_file"
    snapshot = loop.result(*scope)
    assert snapshot["state"] == "completed" and snapshot["auto_review"]["phase"] == "done"
    assert snapshot["report"]["next_cursor"]
    loop.reviewer.step(Event())
    assert len(calls) == (3 if size > 48000 else 1)


@pytest.mark.parametrize("damage", ["missing", "truncated", "cleared", "hole", "digest"])
def test_missing_or_damaged_report_never_approved(hub, tmp_path, damage):
    scope = prepare(hub, tmp_path / "repo", None if damage == "missing" else "中" * 35000)
    c = hub.collaboration
    if damage != "missing":
        ref = c.task_detail(*scope)["evidence_refs"]["report"]
        with hub.transaction():
            if damage == "hole":
                c._sql("DELETE FROM collaboration_chunks WHERE evidence_id=? AND part=2", ref)
            elif damage == "digest":
                c._sql("UPDATE collaboration_evidence SET digest='invalid' WHERE id=?", ref)
            else:
                c._sql(f"UPDATE collaboration_evidence SET {damage}=1 WHERE id=?", ref)
    loop = make(hub, lambda *_: pytest.fail("incomplete input"))
    loop.reviewer.step(Event())
    assert loop.result(*scope)["wait_reason"] == "review_unavailable"


def test_multifile_does_not_approve_failed_section():
    diff = "diff --git a/a b/a\n" + "a" * 40000 + "\ndiff --git a/b b/b\n" + "b" * 40000
    seen = []

    def invoke(payload):
        seen.append(payload["diff"])
        return OK if len(seen) == 1 else dict(verdict="changes_requested", findings="bad dependency")

    response = review_inputs(
        dict(diff=diff, test="syntax"), dict(goal="change", acceptance="tests"), invoke, lambda _: None
    )
    assert response["verdict"] == "changes_requested" and "".join(seen) == diff


def test_transient_errors_and_restart(hub, tmp_path):
    scope = prepare(hub, tmp_path / "repo")
    now = [100.0]
    calls = []

    def reviewer(payload, cancel):
        calls.append(now[0])
        if len(calls) == 1:
            raise ConnectionError
        if len(calls) == 2:
            return {}
        for _ in range(61):
            now[0] += 1
            assert not cancel.is_set()
        return OK

    for when in [100, 104, 105, 119, 120]:
        now[0] = when
        loop = make(hub, reviewer)
        loop.reviewer.clock = lambda: now[0]
        loop.reviewer.step(Event())
    assert calls == [100, 105, 120] and loop.result(*scope)["state"] == "completed"
    assert hub.db.execute("SELECT count(*) FROM collaboration_attempts").fetchone()[0] == 1


def test_retry_limit_and_expired_owner(hub, tmp_path):
    scope = prepare(hub, tmp_path / "repo")
    now = [0]

    def clock():
        return now[0]

    _, first = claim(hub.collaboration, clock)
    assert not claim(hub.collaboration, clock)
    loop = make(hub, lambda *_: {})
    loop.reviewer.clock = clock
    for when in [31, 46]:
        now[0] = when
        loop.reviewer.step(Event())
    with pytest.raises(ValueError):
        first.heartbeat()
    snapshot = loop.result(*scope)
    assert snapshot["auto_review"]["retries"] == 2 and snapshot["wait_reason"] == "review_unavailable"


def test_concurrent_projects(hub, tmp_path):
    scopes = [prepare(hub, tmp_path / name, name) for name in ("a", "b")]
    barrier = Barrier(2)
    seen = []

    def reviewer(payload, cancel):
        seen.append(payload["report"])
        barrier.wait(timeout=10)
        return OK

    loop = make(hub, reviewer)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(loop.reviewer.step, [Event(), Event()]))
    assert sorted(seen) == ["a", "b"]
    assert all(loop.result(*s)["state"] == "completed" for s in scopes)


def test_late_decision_after_cancel(hub, tmp_path):
    scope = prepare(hub, tmp_path / "repo")

    def reviewer(payload, cancel):
        c = hub.collaboration
        c.request_cancel(*scope, c.get_task(*scope)["state_version"])
        return OK

    loop = make(hub, reviewer)
    loop.reviewer.step(Event())
    assert loop.detail(*scope)["state"] == "cancelled"
    assert not hub.db.execute("SELECT * FROM collaboration_reviews").fetchall()


async def test_commit_notification_and_disconnect(hub, tmp_path):
    scope = prepare(hub, tmp_path / "repo")
    loop = make(hub, lambda *_: OK)
    version = loop.detail(*scope)["state_version"]
    detached = asyncio.create_task(loop.wait(*scope, version))
    waiting = asyncio.create_task(loop.wait(*scope, version))
    await asyncio.sleep(0.05)
    detached.cancel()
    with pytest.raises(asyncio.CancelledError):
        await detached
    with pytest.raises(RuntimeError):
        with hub.transaction():
            hub.collaboration.set_wait(*scope, "offline", version)
            raise RuntimeError
    assert not waiting.done()
    await asyncio.to_thread(loop.reviewer.step, Event())
    assert (await asyncio.wait_for(waiting, 2))["resume_version"] > version
    assert loop.detail(*scope)["state"] == "completed" and not hub.collaboration.listeners


@pytest.mark.parametrize(
    "now,last,stage", [(120, None, "first_output"), (190, 10, "idle"), (300, 290, "total")]
)
def test_deadlines(now, last, stage):
    check_progress(61, 300, 0, None, 120, 180)
    with pytest.raises(TimeoutError, match=stage):
        check_progress(now, 300, 0, last, 120, 180)


def test_reopen_db_recovers_review_only(tmp_path):
    path = tmp_path / "recovery.db"
    with_store = HubStore(path)
    try:
        scope = prepare(with_store, tmp_path / "repo")
        claim(with_store.collaboration, lambda: 100)
    finally:
        with_store.close()
    reopened = HubStore(path)
    try:
        reopened.collaboration.reconcile_queue()
        loop = make(reopened, lambda *_: OK)
        loop.reviewer.clock = lambda: 131
        loop.reviewer.step(Event())
        assert loop.result(*scope)["state"] == "completed"
        assert reopened.db.execute("SELECT count(*) FROM collaboration_attempts").fetchone()[0] == 1
    finally:
        reopened.close()


def test_revision_during_review(hub, tmp_path):
    scope = prepare(hub, tmp_path / "repo")

    def reviewer(payload, cancel):
        c = hub.collaboration
        spec = TaskSpec("changed", "new goal", "fake", ("src/a.py",), (), LeadRef("codex"), 1, readonly=True)
        c.revise_task(*scope, spec, c.get_task(*scope)["state_version"])
        return OK

    loop = make(hub, reviewer)
    loop.reviewer.step(Event())
    assert loop.detail(*scope)["revision"] == 2
    assert not hub.db.execute("SELECT * FROM collaboration_reviews").fetchall()


def test_permission_error_no_retry(hub, tmp_path):
    scope = prepare(hub, tmp_path / "repo")

    def denied(*args):
        raise PermissionError

    loop = make(hub, denied)
    loop.reviewer.step(Event())
    job = loop.result(*scope)["auto_review"]
    assert job["phase"] == "blocked" and job["error"] == "permission" and job["retries"] == 0


def test_syntax_check_is_not_behavior_validation(hub, tmp_path):
    c = hub.collaboration
    p, _ = setup_project(hub, tmp_path / "repo", codex_auto_review=True)
    spec = TaskSpec("repair add", "add(2,3)==5", "fake", ("src/a.py",), ("test",), LeadRef("codex"), 1)
    t = approved(c, p, spec)
    a = start(c, p, t)["id"]
    key = t["id"]
    text = "def add(a,b):\n    return a-b\n"
    compile(text, "a.py", "exec")
    c.artifact(p, key, a, "diff", "diff --git a/src/a.py b/src/a.py\n" + " #\n" * 10001 + "+    return a-b\n")
    c.artifact(
        p,
        key,
        a,
        "test",
        json.dumps(
            dict(
                code_digest="abc",
                validation="commands_passed",
                passed_operations=["test"],
                checks=[dict(kind="syntax")],
                behavior_validation="not_run",
            )
        ),
    )
    c.finish_attempt(p, a, result(), 1)

    def reviewer(payload, cancel):
        assert json.loads(payload["test"])["behavior_validation"] == "not_run"
        assert "return a-b" in payload["diff"]
        return dict(verdict="changes_requested", findings="add(2,3) would return -1")

    loop = make(hub, reviewer)
    loop.reviewer.step(Event())
    assert loop.detail(p, key)["review_state"] == "changes_requested"
    assert not hub.db.execute("SELECT * FROM collaboration_integrations").fetchall()


def test_rule_change_during_review(hub, tmp_path):
    scope = prepare(hub, tmp_path / "repo")

    def reviewer(payload, cancel):
        (tmp_path / "repo" / "AGENTS.md").write_text("changed")
        return OK

    loop = make(hub, reviewer)
    loop.reviewer.step(Event())
    snapshot = loop.result(*scope)
    assert snapshot["wait_reason"] == "rules_conflict"
    assert not hub.db.execute("SELECT * FROM collaboration_reviews").fetchall()


def test_needs_human_result_includes_finding(hub, tmp_path):
    scope = prepare(hub, tmp_path / "repo")
    loop = make(hub, lambda *_: dict(verdict="needs_human", findings="need a decision"))
    loop.reviewer.step(Event())
    snapshot = loop.result(*scope)
    assert snapshot["wait_reason"] == "user_decision"
    assert snapshot["review"]["text"] == "need a decision"


def test_no_duplicate_approval_after_review_crash(hub, tmp_path):
    from tests.storage.test_collaboration import review

    c = hub.collaboration
    p, _ = setup_project(hub, tmp_path / "repo", codex_auto_review=True)
    spec = TaskSpec("repair", "test", "fake", ("src/a.py",), ("test",), LeadRef("codex"), 1)
    t = approved(c, p, spec)
    a = start(c, p, t)["id"]
    c.finish_attempt(p, a, result(), 1)
    review(c, p, c.get_task(p, t["id"]))
    c.reconcile_queue()
    loop = make(hub, lambda *_: pytest.fail("must not replay"))
    loop.reviewer.step(Event())
    assert c.get_task(p, t["id"])["wait_reason"] == "integration_unknown"
    assert hub.db.execute("SELECT count(*) FROM collaboration_reviews").fetchone()[0] == 1


def test_live_reviewer_prevents_duplicate_request(hub, tmp_path, monkeypatch):
    from memory_hub.integrations import review_queue

    scope = prepare(hub, tmp_path / "repo")
    _, lease = claim(hub.collaboration, lambda: 1)
    lease.process(4321, "original")
    monkeypatch.setattr(review_queue, "process_identity", lambda pid: "original")
    loop = make(hub, lambda *_: pytest.fail("old process still active"))
    loop.reviewer.clock = lambda: 32
    loop.reviewer.step(Event())
    assert loop.result(*scope)["auto_review"]["error"] == "previous_process_unknown"


def test_v18_pending_report_backfill(tmp_path, monkeypatch):
    from memory_hub.storage import migrations

    path = tmp_path / "legacy.db"
    with monkeypatch.context() as old:
        old.setattr(migrations, "SCHEMA_VERSION", 18)
        legacy = HubStore(path)
        try:
            # The current task writer checks delegation. Keep v18 on disk unchanged.
            legacy.db.execute("CREATE TEMP TABLE delegation_children(child, root, budget)")
            legacy.db.execute("CREATE TEMP TABLE delegation_edges(child, prerequisite)")
            scope = prepare(legacy, tmp_path / "legacy")
            with legacy.transaction():
                legacy.db.execute("DELETE FROM collaboration_artifacts WHERE kind='report'")
        finally:
            legacy.close()
    upgraded = HubStore(path)
    try:
        loop = make(upgraded, lambda *_: OK)
        assert loop.result(*scope)["report"]["text"] == "可见报告"
        loop.reviewer.step(Event())
        assert loop.result(*scope)["state"] == "completed"
    finally:
        upgraded.close()


def test_real_process_synthetic_codex_events(hub, tmp_path, monkeypatch):
    import sys
    from memory_hub.integrations import automatic_review

    scope = prepare(hub, tmp_path / "repo")
    script = (
        "import json,sys,time\n"
        "assert '--output-schema' in sys.argv\n"
        "assert 'report' in sys.stdin.buffer.read().decode('utf-8')\n"
        "time.sleep(.25)\n"
        "answer=json.dumps({'verdict':'approved','findings':'checked'})\n"
        "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':answer}}))\n"
        "print(json.dumps({'type':'turn.completed'}))\n"
    )
    monkeypatch.setattr(automatic_review, "_command", lambda *_: [sys.executable, "-I", "-c", script, "-"])
    loop = make(hub, automatic_review.codex_review)
    loop.reviewer.step(Event())
    assert loop.result(*scope)["state"] == "completed"
    assert hub.db.execute("SELECT pid FROM collaboration_review_jobs").fetchone()[0]
