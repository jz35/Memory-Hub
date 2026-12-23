"""P0.4 behavioral regression suite locking down review, handoff, and task-memory contracts."""

from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from memory_hub.api.web import BrowserSessions
from memory_hub.collaboration_models import (
    ExecutionPolicy,
    LeadRef,
    ReviewDecision,
    RunResult,
    TaskSpec,
)
from memory_hub.integrations.collaboration_policy import digest, rules_digest, verify_local_grant
from memory_hub.storage.store import HubStore


def _grant(project_id, action, version, subject):
    sessions = BrowserSessions(SimpleNamespace(port=12345))
    token, session = sessions.exchange(sessions.ticket()["ticket"])
    headers = {
        "host": "127.0.0.1:12345",
        "origin": "http://127.0.0.1:12345",
        "cookie": "mh_session=" + token,
        "x-csrf-token": session["csrf"],
    }
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/ui/collaboration",
        "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
    }
    assert not sessions.authenticate(scope, headers)
    return verify_local_grant(sessions, scope, project_id, action, version, subject)


def _setup_project(hub, root, **kwargs):
    root.mkdir(exist_ok=True)
    (root / ".git").mkdir(exist_ok=True)
    project_id = hub.create_project("p0-proj", [str(root)])
    policy = ExecutionPolicy(
        str(root),
        ("fake",),
        "local",
        "model",
        ("src/a.py",),
        ("test",),
        rules_digest(root, ("src/a.py",)),
        **kwargs,
    )
    hub.collaboration.configure_project(
        project_id, policy, _grant(project_id, "configure", 0, digest(policy)), 0
    )
    return project_id, policy


def _pending_review_task(c, project_id, spec, key="t1"):
    task = c.create_task(project_id, spec, key)
    task = c.approve_task(
        project_id, task["id"], _grant(project_id, "approve", task["state_version"], task["id"]),
        task["state_version"],
    )
    assert c.claim_task(project_id, task["id"], task["state_version"], "epoch")
    attempt = c.start_attempt(project_id, task["id"], "initial", task["revision"], "epoch")
    finished = c.finish_attempt(project_id, attempt["id"], RunResult(0, False, "success", "code-v1", 4, True), 1)
    assert finished["review_state"] == "pending"
    return finished, attempt


@pytest.fixture
def collab_ctx(tmp_path):
    with closing(HubStore(tmp_path / "p0.sqlite3")) as hub:
        repo = tmp_path / "repo"
        project_id, policy = _setup_project(hub, repo, raw_bytes=12)
        spec = TaskSpec("fix bug", "pytest", "fake", ("src/a.py",), ("test",), LeadRef("codex"), 1)
        yield hub, hub.collaboration, project_id, repo, spec, policy


# 1. Duplicate requests
def test_duplicate_review_idempotent_after_version_advance_and_conflicts_rejected(collab_ctx):
    hub, c, p, _, spec, _ = collab_ctx
    task, attempt = _pending_review_task(c, p, spec, "dup-task")
    original_version = task["state_version"]
    decision = ReviewDecision(attempt["id"], 1, "code-v1", "changes_requested", "fix edge case", ("test",))
    first = c.record_review(p, task["id"], decision, original_version)
    assert first["state_version"] > original_version
    # Same review_id + identical decision succeeds idempotently even with original expected_version.
    replay = c.record_review(p, task["id"], decision, original_version)
    assert replay == first
    # Same review_id with modified findings/verdict/refs must fail with conflict.
    for mutated in (
        replace(decision, verdict="approved"),
        replace(decision, findings="different"),
        replace(decision, validation_refs=("other",)),
    ):
        with pytest.raises(ValueError, match="review conflict"):
            c.record_review(p, task["id"], mutated, original_version)
    # Cancel first task to release repo lock, then reusing its review_id on another task must conflict.
    c.request_cancel(p, task["id"], first["state_version"])
    task2, attempt2 = _pending_review_task(c, p, spec, "dup-task-2")
    with pytest.raises(ValueError, match="review conflict"):
        c.record_review(
            p,
            task2["id"],
            replace(decision, attempt_id=attempt2["id"]),
            task2["state_version"],
        )
    assert hub.db.execute("SELECT count(*) FROM collaboration_reviews").fetchone()[0] == 1


def test_handoff_duplicate_status_update_is_idempotent(tmp_path):
    with closing(HubStore(tmp_path / "h.sqlite3")) as hub:
        p = hub.create_project("One", [])
        rec = hub.create_handoff(p, "Title", "Summary", ["step"], ["a.py"], "claude")
        accepted = hub.update_handoff_status(rec["id"], "accepted", project_id=p, expected_status="open")
        replay = hub.update_handoff_status(rec["id"], "accepted", project_id=p, expected_status="open")
        assert replay == accepted and "conflict" not in replay


# 2. Stale versions
def test_review_rejects_stale_version_revision_and_attempt_without_writing(collab_ctx):
    hub, c, p, _, spec, _ = collab_ctx
    task, attempt = _pending_review_task(c, p, spec, "stale-task")
    base = ReviewDecision(attempt["id"], 1, "code-v1", "approved", "", ("test",))
    for bad_decision, bad_version in (
        (base, task["state_version"] - 1),
        (replace(base, revision=99), task["state_version"]),
        (replace(base, attempt_id="wrong-attempt"), task["state_version"]),
    ):
        with pytest.raises(ValueError):
            c.record_review(p, task["id"], bad_decision, bad_version)
    assert hub.db.execute("SELECT count(*) FROM collaboration_reviews").fetchone()[0] == 0
    assert c.get_task(p, task["id"])["review_state"] == "pending"


def test_handoff_stale_expected_status_returns_conflict_without_mutating(tmp_path):
    with closing(HubStore(tmp_path / "h.sqlite3")) as hub:
        p = hub.create_project("One", [])
        rec = hub.create_handoff(p, "Title", "Summary", [], [], "cursor")
        accepted = hub.update_handoff_status(rec["id"], "accepted", project_id=p, expected_status="open")
        done = hub.update_handoff_status(rec["id"], "done", project_id=p, expected_status="accepted")
        stale = hub.update_handoff_status(rec["id"], "accepted", project_id=p, expected_status="open")
        assert stale == {**done, "conflict": True}
        assert accepted["status"] == "accepted"
        assert hub.get_handoff(rec["id"], project_id=p)["status"] == "done"


# 3. Code and rules drift
def test_review_and_integration_reject_code_and_rules_drift(collab_ctx):
    hub, c, p, repo, spec, _ = collab_ctx
    task, attempt = _pending_review_task(c, p, spec, "drift-task")
    stale_code = ReviewDecision(attempt["id"], 1, "stale-digest", "approved", "", ("test",))
    with pytest.raises(ValueError):
        c.record_review(p, task["id"], stale_code, task["state_version"])
    assert c.get_task(p, task["id"])["review_state"] == "pending"

    # Mutate repository AGENTS.md -> rules digest drift must fail closed.
    (repo / "AGENTS.md").write_text("updated rule", encoding="utf-8")
    valid = ReviewDecision(attempt["id"], 1, "code-v1", "approved", "", ("test",))
    with pytest.raises(ValueError, match="rules changed"):
        c.record_review(p, task["id"], valid, task["state_version"])
    assert hub.db.execute("SELECT count(*) FROM collaboration_reviews").fetchone()[0] == 0

    # Restore rules, approve review, then verify begin_integration rejects stale code/version.
    (repo / "AGENTS.md").unlink()
    reviewed = c.record_review(p, task["id"], valid, task["state_version"])
    with pytest.raises(ValueError):
        c.begin_integration(p, task["id"], "stale-digest", "before", "after", reviewed["state_version"])
    with pytest.raises(ValueError):
        c.begin_integration(p, task["id"], "code-v1", "before", "after", reviewed["state_version"] - 1)


# 4. Permission revocation and pause
def test_review_fails_closed_when_paused_disabled_or_lead_revoked(collab_ctx):
    import time

    hub, c, p, _, spec, policy = collab_ctx
    lead = c.issue_lead(p, "lead", _grant(p, "issue_lead", 0, digest("lead")))
    credential = digest([p, lead["token"]])
    pol = replace(
        policy,
        mode="semi",
        preapproved=True,
        approved_lead_digest=credential,
        expires_at=int(time.time()) + 300,
    )
    c.configure_project(p, pol, _grant(p, "configure", 1, digest(pol)), 1)
    spec = replace(spec, policy_revision=2)

    t_pause, a_pause = _pending_review_task(c, p, spec, "pause-task")
    d_pause = ReviewDecision(a_pause["id"], 1, "code-v1", "approved", "", ("test",))
    hub.pause(p)
    with pytest.raises(ValueError):
        c.record_review(p, t_pause["id"], d_pause, t_pause["state_version"])
    hub.pause(p, False)
    paused_state = c.get_task(p, t_pause["id"])
    assert paused_state["wait_reason"] == "project_paused"
    c.request_cancel(p, t_pause["id"], paused_state["state_version"])

    # Create task preapproved via lead credential; revoking lead sets wait_reason="lead_revoked".
    t_rev = c.create_task(p, spec, "revoke-task", credential_digest=credential)
    assert t_rev["state"] == "authorized"
    assert c.claim_task(p, t_rev["id"], t_rev["state_version"], "epoch")
    a_rev = c.start_attempt(p, t_rev["id"], "initial", t_rev["revision"], "epoch")
    t_rev = c.finish_attempt(p, a_rev["id"], RunResult(0, False, "success", "code-v1", 4, True), 1)
    d_rev = ReviewDecision(a_rev["id"], 1, "code-v1", "approved", "", ("test",))
    c.revoke_lead(p, lead["id"], _grant(p, "revoke_lead", 0, lead["id"]))
    after_revoke = c.get_task(p, t_rev["id"])
    assert after_revoke["wait_reason"] == "lead_revoked"
    with pytest.raises(ValueError):
        c.record_review(p, t_rev["id"], d_rev, after_revoke["state_version"])

    # Disable policy -> review fails closed.
    disabled = replace(pol, enabled=False)
    c.configure_project(p, disabled, _grant(p, "configure", 2, digest(disabled)), 2)
    with pytest.raises(ValueError):
        c.record_review(p, t_rev["id"], d_rev, after_revoke["state_version"])
    assert hub.db.execute("SELECT count(*) FROM collaboration_reviews").fetchone()[0] == 0


def test_handoff_and_task_memory_fail_closed_when_project_paused(tmp_path):
    with closing(HubStore(tmp_path / "p.sqlite3")) as hub:
        p = hub.create_project("One", [])
        h = hub.create_handoff(p, "Title", "Summary", ["step"], ["a.py"], "codex")
        cp = hub.save_task_checkpoint(p, "Initial summary", title="Task A", tool="codex")
        hub.pause(p)
        with pytest.raises(ValueError):
            hub.get_handoff(h["id"], project_id=p)
        with pytest.raises(ValueError):
            hub.update_handoff_status(h["id"], "accepted", project_id=p, expected_status="open")
        with pytest.raises(ValueError):
            hub.get_task_context(p, task_id=cp["task_id"])
        with pytest.raises(ValueError):
            hub.save_task_checkpoint(p, "More notes", task_id=cp["task_id"], tool="codex")


# 5. Summary, evidence, and token truncation
def test_handoff_evidence_and_task_context_truncation_preserve_integrity(collab_ctx):
    hub, c, p, _, spec, _ = collab_ctx
    long_summary = "S" * 600
    h = hub.create_handoff(p, "Long", long_summary, ["step-1", "step-2"], ["src/a.py"], "claude")
    detail = hub.get_handoff(h["id"], max_chars=256, project_id=p)
    assert len(detail["summary"]) == 256
    assert detail["truncated"] is True
    assert detail["next_steps"] == [] and detail["files"] == []

    # Review findings evidence pagination across multi-byte UTF-8 characters.
    task, attempt = _pending_review_task(c, p, spec, "ev-task")
    findings = "发现并发问题：" + ("边界汉字测试" * 1600)
    decision = ReviewDecision(attempt["id"], 1, "code-v1", "changes_requested", findings, ("test",))
    c.record_review(p, task["id"], decision, task["state_version"])
    event = c.list_events(p, task["id"])["items"][-1]
    page1 = c.read_evidence(p, task["id"], event["evidence_id"], max_chars=4096)
    assert not page1["truncated"] and len(page1["text"]) == 4096 and page1["next_cursor"]
    collected = page1["text"]
    cursor = page1["next_cursor"]
    while cursor:
        nxt = c.read_evidence(p, task["id"], event["evidence_id"], cursor=cursor, max_chars=4096)
        collected += nxt["text"]
        cursor = nxt.get("next_cursor")
    assert collected == findings

    # Task context token budget reports omitted_sections when sections overflow 300 tokens.
    cp = hub.save_task_checkpoint(
        p,
        "Detailed summary " * 80,
        title="Budget Task",
        goal="Long goal description " * 60,
        decisions=[f"DECISION-{i}: keep deterministic contract" for i in range(6)],
        remaining=[f"NEXT-{i}: verify edge case" for i in range(6)],
        files=[f"src/mod_{i}.py" for i in range(6)],
        tool="codex",
    )
    ctx = hub.get_task_context(p, task_id=cp["task_id"], max_tokens=300)
    assert ctx["estimated_tokens"] <= 300
    assert ctx["truncated"] is True
    assert len(ctx["omitted_sections"]) > 0


# 6. Cross-project references
def test_cross_project_references_rejected_across_review_handoff_and_task_memory(collab_ctx):
    hub, c, p, _, spec, _ = collab_ctx
    other = hub.create_project("other", [])
    task, attempt = _pending_review_task(c, p, spec, "xp-task")
    decision = ReviewDecision(attempt["id"], 1, "code-v1", "approved", "", ("test",))
    with pytest.raises(ValueError):
        c.record_review(other, task["id"], decision, task["state_version"])
    assert c.get_task(p, task["id"])["review_state"] == "pending"

    hub.add_message(p, "s1", "codex", "m1", "user", "alpha evidence", source="fixture", position=0)
    other_topic = hub.create_topic(other, "Foreign", [])
    with pytest.raises(ValueError, match="topic"):
        hub.create_handoff(p, "Bad", "", [], [], "cursor", topic_id=other_topic)
    with pytest.raises(ValueError, match="session"):
        hub.create_handoff(other, "Bad", "", [], [], "cursor", source_session_id="codex:s1")
    h = hub.create_handoff(p, "Good", "ok", [], [], "cursor")
    with pytest.raises(ValueError):
        hub.get_handoff(h["id"], project_id=other)
    with pytest.raises(ValueError):
        hub.update_handoff_status(h["id"], "accepted", project_id=other, expected_status="open")

    cp = hub.save_task_checkpoint(p, "Alpha task", title="Alpha", tool="codex")
    with pytest.raises(ValueError):
        hub.get_task_context(other, task_id=cp["task_id"])
    with pytest.raises(ValueError):
        hub.save_task_checkpoint(other, "Cross write", task_id=cp["task_id"], tool="codex")
