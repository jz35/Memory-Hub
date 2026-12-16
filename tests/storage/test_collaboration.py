from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from memory_hub.api.web import BrowserSessions
from memory_hub.collaboration_models import (
    ExecutionPolicy,
    LeadRef,
    TaskSpec,
    RunResult,
    ReviewDecision,
    RunnerEvent,
)
from memory_hub.integrations.collaboration_policy import verify_local_grant, digest, rules_digest
from memory_hub.storage.store import HubStore


def grant(p, action, version, subject):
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
    return verify_local_grant(sessions, scope, p, action, version, subject)


def setup_project(hub, root, **kwargs):
    root.mkdir(exist_ok=True)
    (root / ".git").mkdir(exist_ok=True)
    p = hub.create_project("test", [str(root)])
    pol = ExecutionPolicy(
        str(root),
        ("fake",),
        "local",
        "model",
        ("src/a.py",),
        ("test",),
        rules_digest(root, ("src/a.py",)),
        **kwargs,
    )
    hub.collaboration.configure_project(p, pol, grant(p, "configure", 0, digest(pol)), 0)
    return p, pol


@pytest.fixture
def ctx(tmp_path):
    hub = HubStore(tmp_path / "hub.db")
    p, policy = setup_project(hub, tmp_path / "repo", raw_bytes=12)
    spec = TaskSpec("fix", "tests", "fake", ("src/a.py",), ("test",), LeadRef("codex"), 1)
    yield hub, hub.collaboration, p, spec, policy
    hub.close()


def approved(c, p, spec, key="a"):
    t = c.create_task(p, spec, key)
    return c.approve_task(p, t["id"], grant(p, "approve", t["state_version"], t["id"]), t["state_version"])


def start(c, p, t, reason="initial"):
    assert c.claim_task(p, t["id"], t["state_version"], "epoch")
    return c.start_attempt(p, t["id"], reason, t["revision"], "epoch")


def result(code="abc"):
    return RunResult(0, False, "success", code, 4, True)


def review(c, p, t, verdict="approved"):
    decision = ReviewDecision(
        t["attempt_id"],
        t["revision"],
        t["code_digest"],
        verdict,
        "issues" if verdict != "approved" else "",
        ("test",),
    )
    return c.record_review(p, t["id"], decision, t["state_version"])


def test_concurrent_proposals_and_claims(ctx):
    hub, c, p, spec, policy = ctx
    with ThreadPoolExecutor(4) as pool:
        tasks = list(pool.map(lambda _: c.create_task(p, spec, "key"), range(8)))
        t = tasks[0]
        assert len({x["id"] for x in tasks}) == 1 and t["state"] == "proposed"
        with pytest.raises(ValueError):
            c.create_task(p, replace(spec, goal="other"), "key")
        assert not c.claim_task(p, t["id"], t["state_version"], "x")
        t = approved(c, p, spec, "key")
        assert sum(pool.map(lambda _: c.claim_task(p, t["id"], t["state_version"], "epoch"), range(8))) == 1
    assert hub.db.execute("SELECT count(*) FROM sync_outbox").fetchone()[0] == 0


@pytest.mark.parametrize("change", ["cancel", "revision", "pause"])
def test_late_result(ctx, change):
    hub, c, p, spec, _ = ctx
    t = approved(c, p, spec)
    a = start(c, p, t)
    t = c.get_task(p, t["id"])
    if change == "cancel":
        c.request_cancel(p, t["id"], t["state_version"])
    elif change == "revision":
        c.revise_task(p, t["id"], replace(spec, goal="next"), t["state_version"])
    else:
        hub.pause(p)
        with pytest.raises(ValueError):
            c.get_task(p, t["id"])
        hub.pause(p, False)
    c.finish_attempt(p, a["id"], result(), 1)
    now = c.get_task(p, t["id"])
    assert now["review_state"] == "none" and not now["code_digest"]
    assert not c.claim_task(p, t["id"], now["state_version"], "other")
    assert now["revision"] == (2 if change == "revision" else 1)


def test_review_integration_and_completion(ctx):
    hub, c, p, spec, _ = ctx
    t = approved(c, p, spec)
    a = start(c, p, t)
    t = c.finish_attempt(p, a["id"], result(), 1)
    assert t["column"] == "审查中"
    with pytest.raises(ValueError):
        review(c, p, dict(t, code_digest="stale"))
    t = review(c, p, t)
    with pytest.raises(ValueError):
        c.mark_feedback_complete(p, t["id"], "abc", "summary", t["state_version"])
    i = c.begin_integration(p, t["id"], "abc", "before", "after", t["state_version"])
    with pytest.raises(ValueError):
        c.begin_integration(p, t["id"], "abc", "before", "after", t["state_version"])
    t = c.finish_integration(p, i["id"], "after", True)
    assert t["state"] != "completed"
    t = c.mark_feedback_complete(p, t["id"], "abc", "summary", t["state_version"])
    assert t["state"] == "completed" and t["column"] == "已完成"
    assert hub.get_collaboration_task(p, t["id"]) == t


def test_rework_limit_and_recovery(ctx):
    _, c, p, spec, _ = ctx
    t = approved(c, p, spec)
    a = start(c, p, t)
    t = c.finish_attempt(p, a["id"], replace(result(), is_error=True), 1)
    assert t["review_state"] == "none"
    t = c.resume_task(p, t["id"], t["state_version"])
    for i in range(3):
        a = start(c, p, t, "rework" if i else "recovery")
        t = c.finish_attempt(p, a["id"], result(), 1)
        t = review(c, p, t, "changes_requested")
    assert t["rework_count"] == 2 and t["wait_reason"] == "rework_limit"
    assert t["execution_seconds"] == 16


def test_events_and_evidence(ctx):
    hub, c, p, spec, _ = ctx
    t = approved(c, p, spec)
    a = start(c, p, t)
    key = t["id"]
    event = RunnerEvent(a["id"], "evt1", 1, "tool_result", "hello")
    first = c.append_event(p, key, event)
    assert c.append_event(p, key, event) == first
    with pytest.raises(ValueError):
        c.append_event(p, key, replace(event, text="conflict"))
    with pytest.raises(ValueError):
        c.append_event(p, key, replace(event, kind="thinking", source_key="hidden"))
    second = c.append_event(p, key, replace(event, source_key="evt3", source_seq=3, text="汉字汉字"))
    page = hub.list_collaboration_events(p, key, after_seq=first["seq"], limit=1)
    assert page["items"][0]["gap"] and page["items"][0]["seq"] == second["seq"]
    evidence = hub.read_collaboration_evidence(p, key, second["evidence_id"], max_chars=1)
    assert evidence["truncated"] and evidence["text"] == "汉" and evidence["next_cursor"]
    other = hub.create_project("other", [])
    for read, args in [
        (c.get_task, (key,)),
        (c.list_events, (key,)),
        (c.read_evidence, (key, first["evidence_id"])),
    ]:
        with pytest.raises(ValueError):
            read(other, *args)
    assert "hello" not in json.dumps(page)


def test_repository_lock_kept_on_wait_and_released_on_cancel(ctx, tmp_path):
    hub, c, p, spec, pol = ctx
    other = tmp_path / "linked"
    other.mkdir()
    (other / ".git").mkdir()
    (other / ".git/commondir").write_text(str(tmp_path / "repo/.git"))
    p2, _ = setup_project(hub, other)
    a = approved(c, p, spec)
    b = approved(c, p2, spec)
    attempt = start(c, p, a)
    t = c.finish_attempt(p, attempt["id"], result(), 1)
    assert not c.claim_task(p2, b["id"], b["state_version"], "worker2")
    t = c.set_wait(p, t["id"], "user_decision", t["state_version"])
    assert t["waiting_since"] and t["column"] == "需要你"
    assert not c.claim_task(p2, b["id"], b["state_version"], "worker2")
    c.request_cancel(p, t["id"], t["state_version"])
    assert c.claim_task(p2, b["id"], b["state_version"], "worker2")


def test_policy_change_and_missing_versions_fail_closed(ctx, tmp_path):
    _, c, p, spec, policy = ctx
    t = approved(c, p, spec)
    with pytest.raises(ValueError):
        c.request_cancel(p, t["id"], None)
    (tmp_path / "repo/AGENTS.md").write_text("new rule")
    with pytest.raises(ValueError, match="rules changed"):
        c.claim_task(p, t["id"], t["state_version"], "worker")
    pol = replace(policy, rules_digest=rules_digest(tmp_path / "repo", spec.allowed_paths))
    c.configure_project(p, pol, grant(p, "configure", 1, digest(pol)), 1)
    assert not c.claim_task(p, t["id"], t["state_version"], "worker")
    assert c.get_task(p, t["id"])["stop_requested"]


def test_snapshot_paging_and_core_evidence(ctx):
    hub, c, p, spec, _ = ctx
    t = approved(c, p, spec)
    c.create_task(p, spec, "two")
    page = hub.list_collaboration_tasks(p, filters={"runner": "fake"}, limit=1)
    c.create_task(p, spec, "three")
    with pytest.raises(ValueError):
        c.list_tasks(p, cursor=page["next_cursor"])
    assert (
        c.list_tasks(p, filters={"runner": "fake"}, cursor=page["next_cursor"])["items"][0]["id"] == t["id"]
    )
    a = start(c, p, t)
    text = "a" * 8191 + "汉字" + "b" * 71
    event = RunnerEvent(a["id"], "diff", 1, "diff", text)
    ref = c.append_event(p, t["id"], event)
    first = c.read_evidence(p, t["id"], ref["evidence_id"], max_chars=8192)
    second = c.read_evidence(p, t["id"], ref["evidence_id"], first["next_cursor"])
    assert first["text"] + second["text"] == text
    c.append_event(
        p,
        t["id"],
        replace(event, source_key="secret", source_seq=2, text="ANTHROPIC_AUTH_TOKEN=private-value"),
    )
    assert "private-value" not in str(list(hub.db.iterdump()))


def test_delivery_and_restart_are_not_reviews(ctx):
    hub, c, p, spec, _ = ctx
    t = approved(c, p, spec)
    a = start(c, p, t)
    assert c.recover_candidates(p, "new")[0]["id"] == t["id"]
    t = c.finish_attempt(p, a["id"], result(), 1)
    d = c.prepare_delivery(p, t["id"], "result", "payload", 1)
    assert d["created"] and not c.prepare_delivery(p, t["id"], "result", "payload", 1)["created"]
    t = c.update_delivery(p, d["id"], "unknown", "receipt")
    assert t["review_state"] == "pending"
    hub.close()
    with closing(HubStore(hub.path)) as reopened:
        tasks = reopened.collaboration
        assert tasks.recover_candidates(p, "next")[0]["id"] == t["id"]
        assert tasks.get_task(p, t["id"]) == t
        assert not tasks.prepare_delivery(p, t["id"], "result", "payload", 1)["created"]


def test_cancel_during_integration_does_not_hide_real_effect(ctx):
    _, c, p, spec, _ = ctx
    t = approved(c, p, spec)
    a = start(c, p, t)
    t = review(c, p, c.finish_attempt(p, a["id"], result(), 1))
    i = c.begin_integration(p, t["id"], "abc", "before", "after", t["state_version"])
    c.request_cancel(p, t["id"], c.get_task(p, t["id"])["state_version"])
    c.finish_integration(p, i["id"], "after", True)
    after = c.get_task(p, t["id"])
    assert after["state"] == "cancelled" and after["integration_state"] == "applied_validated"
    with pytest.raises(ValueError):
        c.mark_feedback_complete(p, t["id"], "abc", "feedback", after["state_version"])


def test_rollback_on_event_failure(ctx, monkeypatch):
    _, c, p, spec, _ = ctx

    def fail(*args, **kwargs):
        raise RuntimeError("event")

    monkeypatch.setattr(c, "_event", fail)
    with pytest.raises(RuntimeError):
        c.create_task(p, spec, "rollback")
    assert c.list_tasks(p)["items"] == []


def test_session_binding_and_terminal_failure(ctx, tmp_path):
    _, c, p, spec, _ = ctx
    t = approved(c, p, spec)
    key = t["id"]
    assert c.claim_task(p, key, t["state_version"], "epoch")
    c.bind_workspace(p, key, "workspace", str(tmp_path / "external"), "base")
    a = c.start_attempt(p, key, "initial", 1, "epoch")
    c.bind_session(p, key, "fake", "session", None, "workspace")
    with pytest.raises(ValueError):
        c.bind_session(p, key, "fake", "different", None, "workspace")
    failed = c.finish_attempt(p, a["id"], replace(result(), seconds=5401), 1)
    assert failed["state"] == "failed" and not failed["occupied"]
    assert failed["review_state"] == "none"


def test_pause_claim_and_review_require_new_approval(ctx):
    hub, c, p, spec, _ = ctx
    t = approved(c, p, spec)
    key = t["id"]
    assert c.claim_task(p, key, t["state_version"], "first")
    for phase in ("claimed", "finished"):
        hub.pause(p)
        hub.pause(p, False)
        t = c.get_task(p, key)
        assert t["stop_requested"] and t["occupied"] and t["execution_state"] != "claimed"
        version = t["state_version"]
        t = c.approve_task(p, key, grant(p, "approve", version, key), version)
        if phase == "claimed":
            a = start(c, p, t)
            c.finish_attempt(p, a["id"], result(), 1)
        else:
            assert t["review_state"] == "pending" and t["execution_state"] == "finished"
            assert not c.claim_task(p, key, t["state_version"], "other")


def test_drift_into_nested_project_blocks_claim(ctx, tmp_path):
    hub, c, p, spec, _ = ctx
    t = approved(c, p, spec)
    child = tmp_path / "repo" / "src"
    child.mkdir()
    other = hub.create_project("nested", [str(child)])
    hub.pause(other)
    with pytest.raises(ValueError, match="project boundary"):
        c.claim_task(p, t["id"], t["state_version"], "worker")


def test_preapproval_bound_to_approved_lead(ctx):
    _, c, p, spec, policy = ctx
    lead = digest("authorized lead")
    pol = replace(policy, preapproved=True, approved_lead_digest=lead)
    c.configure_project(p, pol, grant(p, "configure", 1, digest(pol)), 1)
    spec = replace(spec, policy_revision=2)
    assert c.create_task(p, spec, "untrusted", lead_digest=digest("other"))["state"] == "proposed"
    assert c.create_task(p, spec, "trusted", lead_digest=lead)["state"] == "authorized"


def test_wait_does_not_authorize_and_receipt_is_idempotent(ctx):
    _, c, p, spec, _ = ctx
    t = approved(c, p, spec)
    key = t["id"]
    a = start(c, p, t)
    t = c.finish_attempt(p, a["id"], result(), 1)
    t = c.set_wait(p, key, "permission", t["state_version"])
    with pytest.raises(ValueError):
        c.prepare_delivery(p, key, "result", "payload", 1)
    t = c.clear_wait(p, key, t["state_version"])
    assert not t["waiting_since"]
    d = c.prepare_delivery(p, key, "result", "payload", 1)
    receipt = c.update_delivery(p, d["id"], "acknowledged", "ref")
    assert receipt == c.update_delivery(p, d["id"], "acknowledged", "ref")
    assert receipt["review_state"] == "pending"


def test_global_slots_are_independent_of_repo_locks(ctx, tmp_path):
    hub, c, p, spec, _ = ctx
    projects = [p] + [setup_project(hub, tmp_path / name)[0] for name in ("two", "three")]
    tasks = [approved(c, project, spec) for project in projects]
    attempts = [start(c, project, t) for project, t in zip(projects[:2], tasks[:2], strict=True)]
    third = tasks[2]
    assert not c.claim_task(projects[2], third["id"], third["state_version"], "epoch")
    c.finish_attempt(p, attempts[0]["id"], result(), 1)
    assert c.claim_task(projects[2], third["id"], third["state_version"], "epoch")


def test_can_disable_after_rule_drift_and_preserve_old_revision(ctx, tmp_path):
    _, c, p, spec, policy = ctx
    t = approved(c, p, spec)
    key = t["id"]
    c.revise_task(p, key, replace(spec, goal="new goal"), t["state_version"])
    assert c.get_revision(p, key, 1)["spec"]["goal"] == spec.goal
    assert c.get_revision(p, key, 2)["spec"]["goal"] == "new goal"
    (tmp_path / "repo/AGENTS.md").write_text("changed")
    disabled = replace(policy, enabled=False)
    c.configure_project(p, disabled, grant(p, "configure", 1, digest(disabled)), 1)
    assert c.get_task(p, key)["stop_requested"]
    with pytest.raises(ValueError, match="disabled"):
        c.create_task(p, spec, "after")


def test_review_replay_and_findings(ctx):
    _, c, p, spec, _ = ctx
    t = approved(c, p, spec)
    a = start(c, p, t)
    t = c.finish_attempt(p, a["id"], result(), 1)
    d = ReviewDecision(a["id"], 1, "abc", "changes_requested", "fix test", ("test",))
    key = t["id"]
    first = c.record_review(p, key, d, t["state_version"])
    assert c.record_review(p, key, d, t["state_version"]) == first
    with pytest.raises(ValueError):
        c.record_review(p, key, replace(d, findings="different"), t["state_version"])
    event = c.list_events(p, key)["items"][-1]
    assert event["kind"] == "review"
    assert c.read_evidence(p, key, event["evidence_id"])["text"] == "fix test"


def test_workspace_requires_current_write_claim(ctx):
    _, c, p, spec, _ = ctx
    t = approved(c, p, spec)
    with pytest.raises(ValueError):
        c.workspace_context(p, t["id"])
    assert c.claim_task(p, t["id"], t["state_version"], "worker")
    assert c.workspace_context(p, t["id"])[0]["occupied"]
    c.request_cancel(p, t["id"], c.get_task(p, t["id"])["state_version"])
    with pytest.raises(ValueError):
        c.workspace_context(p, t["id"])


@pytest.mark.parametrize("mode,auto", [("semi", False), ("autonomous", False), ("autonomous", True)])
def test_scoped_preapproval(ctx, mode, auto, monkeypatch):
    import time
    _, c, p, spec, policy = ctx
    lead = c.issue_lead(p, "trusted", grant(p, "issue_lead", 0, digest("trusted")))
    credential = digest([p, lead["token"]])
    expiry = int(time.time()) + 100
    pol = replace(policy, mode=mode, preapproved=True, approved_lead_digest=credential,
                  auto_accept=auto, expires_at=expiry)
    c.configure_project(p, pol, grant(p, "configure", 1, digest(pol)), 1)
    spec = replace(spec, policy_revision=2)
    assert c.create_task(p, spec, "other", lead_digest=credential)["state"] == "proposed"
    t = c.create_task(p, spec, "trusted", credential_digest=credential)
    assert t["state"] == "authorized"
    a = start(c, p, t)
    t = review(c, p, c.finish_attempt(p, a["id"], result(), 1))
    assert t["wait_reason"] == (None if auto else "accept_changes")
    with monkeypatch.context() as m:
        m.setattr(time, "time", lambda: expiry)
        assert c.create_task(p, spec, "expired", credential_digest=credential)["state"] == "proposed"
    c.revoke_lead(p, lead["id"], grant(p, "revoke_lead", 0, lead["id"]))
    assert c.get_task(p, t["id"])["wait_reason"] == "lead_revoked"
    assert c.create_task(p, spec, "revoked", credential_digest=credential)["state"] == "proposed"


def batch_setup(ctx):
    import time
    _, c, p, spec, policy = ctx
    lead = c.issue_lead(p, "lead", grant(p, "issue_lead", 0, digest("lead")))
    credential = digest([p, lead["token"]])
    policy = replace(policy, mode="autonomous", preapproved=True, approved_lead_digest=credential,
                     expires_at=int(time.time()) + 100)
    c.configure_project(p, policy, grant(p, "configure", 1, digest(policy)), 1)
    spec = replace(spec, readonly=True, allowed_commands=(), policy_revision=2)

    def submit(items):
        return c.delegate(p, "batch", spec, items, credential, digest)

    return c, p, spec, submit


def test_delegate_graph_and_replay(ctx):
    c, p, spec, submit = batch_setup(ctx)
    for invalid in [[(spec, [0], 1)], [(spec, [], 5400), (spec, [], 1)],
                    [(spec, [], 1), (replace(spec, readonly=False), [], 1)]]:
        with pytest.raises(ValueError):
            submit(invalid)
        assert not c.runnable()
    items = [(spec, [], 10), (spec, [0], 10)]
    group = submit(items)
    c.reconcile_queue()
    assert submit(items) == group
    root = group["root_task_id"]
    first, second = [r["id"] for r in group["items"]]
    assert [r["id"] for r in c.runnable()] == [first]
    assert not c.claim_task(p, second, 1, "epoch")
    for key in [first, second]:
        a = start(c, p, c.get_task(p, key))
        assert a["seconds_left"] == 10
        t = review(c, p, c.finish_attempt(p, a["id"], result(), 1))
        c.mark_feedback_complete(p, key, t["code_digest"], "feedback", t["state_version"])
    final = c.subtasks(p, root)
    assert final["state"] == "completed" and final["spent"] == 8


@pytest.mark.parametrize("cancel", [False, True])
def test_delegate_cancel_and_failure(ctx, cancel):
    c, p, spec, submit = batch_setup(ctx)
    group = submit([(spec, [], 2), (spec, [0], 3)])
    root = group["root_task_id"]
    if cancel:
        c.request_cancel(p, root, group["state_version"])
    else:
        a = start(c, p, c.get_task(p, group["items"][0]["id"]))
        c.finish_attempt(p, a["id"], result(), 1)
    final = c.subtasks(p, root)
    assert not c.runnable()
    assert final["state"] == ("cancelled" if cancel else "failed")
    assert all(i["state"] == final["state"] for i in final["items"])
