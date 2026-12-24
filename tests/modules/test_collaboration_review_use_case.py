"""Application, concurrency, and mid-transaction rollback tests for ReviewTaskUseCase."""

from concurrent.futures import ThreadPoolExecutor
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
from memory_hub.modules.collaboration.domain.review import (
    ReviewTarget,
    canonical_decision_payload,
)
from memory_hub.modules.collaboration.public import ReviewTaskCommand, ReviewTaskUseCase
from memory_hub.storage.store import HubStore


class _FakePort:
    def __init__(self, target: ReviewTarget, existing=None):
        self.target = target
        self.existing = existing
        self.events: list[str] = []
        self.persisted = None

    def run_in_transaction(self, fn):
        self.events.append("tx_begin")
        try:
            res = fn()
            self.events.append("tx_commit")
            return res
        except BaseException:
            self.events.append("tx_rollback")
            raise

    def require_task_scope(self, project_id, task_id):
        self.events.append("scope")
        if project_id != self.target.project_id or task_id != self.target.task_id:
            raise ValueError("wrong scope")

    def find_existing_review(self, review_id):
        self.events.append("lookup")
        return self.existing

    def load_public_task(self, project_id, task_id):
        self.events.append("load_public")
        return {"id": task_id, "state_version": self.target.state_version}

    def load_review_target(self, project_id, task_id):
        self.events.append("load_target")
        return self.target

    def persist_review_transition(
        self, project_id, task_id, expected_version, decision, encoded_decision, transition
    ):
        self.events.append("persist")
        self.persisted = (expected_version, decision, encoded_decision, transition)
        return {"id": task_id, "state_version": expected_version + 1, **transition.task_changes}


def _fake_target() -> ReviewTarget:
    return ReviewTarget(
        project_id="p1",
        task_id="t1",
        state="active",
        state_version=4,
        revision=1,
        attempt_id="a1",
        code_digest="cd1",
        review_state="pending",
        wait_reason=None,
        readonly=False,
        rework_count=0,
        execution_seconds=5,
        spec_rework_limit=None,
        grant_id="g1",
        policy_grant_id="g1",
        policy_mode="legacy",
        policy_auto_accept=False,
        policy_rework_limit=2,
        policy_total_seconds=60,
    )


def test_use_case_execution_order_and_replay_short_circuit():
    port = _FakePort(_fake_target())
    uc = ReviewTaskUseCase(port)
    decision = ReviewDecision("a1", 1, "cd1", "approved", "", ("ev-1",), "rev-1")
    result = uc.execute_with_status(
        ReviewTaskCommand(
            project_id="p1",
            task_id="t1",
            decision=decision,
            expected_version=4,
            authorize=lambda: port.events.append("authorize"),
            validate_evidence_refs=lambda: port.events.append("validate_refs"),
        )
    )
    assert result.replayed is False
    assert port.events == ["tx_begin", "scope", "authorize", "lookup", "validate_refs", "load_target", "persist", "tx_commit"]

    replay_port = _FakePort(
        replace(_fake_target(), state_version=9),
        existing={"task_id": "t1", "decision": canonical_decision_payload(decision)},
    )
    replay_uc = ReviewTaskUseCase(replay_port)
    replayed = replay_uc.execute_with_status(
        ReviewTaskCommand(
            project_id="p1",
            task_id="t1",
            decision=decision,
            expected_version=4,
            authorize=lambda: replay_port.events.append("authorize"),
            validate_evidence_refs=lambda: replay_port.events.append("validate_refs"),
        )
    )
    assert replayed.replayed is True
    assert replayed.task["state_version"] == 9
    assert replay_port.events == ["tx_begin", "scope", "authorize", "lookup", "load_public", "tx_commit"]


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


def _setup_pending(tmp_path):
    hub = HubStore(tmp_path / "collab.sqlite3")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    p = hub.create_project("p1", [str(repo)])
    policy = ExecutionPolicy(
        str(repo),
        ("fake",),
        "local",
        "model",
        ("src/a.py",),
        ("test",),
        rules_digest(repo, ("src/a.py",)),
        raw_bytes=12,
    )
    c = hub.collaboration
    c.configure_project(p, policy, _grant(p, "configure", 0, digest(policy)), 0)
    spec = TaskSpec("fix", "tests", "fake", ("src/a.py",), ("test",), LeadRef("codex"), 1)
    t = c.create_task(p, spec, "k1")
    t = c.approve_task(p, t["id"], _grant(p, "approve", t["state_version"], t["id"]), t["state_version"])
    assert c.claim_task(p, t["id"], t["state_version"], "epoch")
    a = c.start_attempt(p, t["id"], "initial", t["revision"], "epoch")
    t = c.finish_attempt(p, a["id"], RunResult(0, False, "success", "code-v1", 4, True), 1)
    return hub, c, p, t, a


def test_concurrent_distinct_reviews_allow_only_one_winner(tmp_path):
    hub, c, p, t, a = _setup_pending(tmp_path)
    with closing(hub):
        base_ver = t["state_version"]

        def submit(idx):
            decision = ReviewDecision(
                a["id"], 1, "code-v1", "approved", f"ok-{idx}", ("test",), f"rev-{idx}"
            )
            try:
                c.record_review(p, t["id"], decision, base_ver)
                return True
            except ValueError:
                return False

        with ThreadPoolExecutor(8) as pool:
            outcomes = list(pool.map(submit, range(8)))
        assert sum(outcomes) == 1
        assert hub.db.execute("SELECT count(*) FROM collaboration_reviews").fetchone()[0] == 1
        assert c.get_task(p, t["id"])["state_version"] == base_ver + 1


def test_concurrent_identical_review_retries_are_idempotent(tmp_path):
    hub, c, p, t, a = _setup_pending(tmp_path)
    with closing(hub):
        base_ver = t["state_version"]
        decision = ReviewDecision(a["id"], 1, "code-v1", "approved", "ok", ("test",), "rev-same")
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda _: c.record_review(p, t["id"], decision, base_ver), range(8)))
        assert all(r["state_version"] == base_ver + 1 for r in results)
        assert hub.db.execute("SELECT count(*) FROM collaboration_reviews").fetchone()[0] == 1
        review_events = hub.db.execute(
            "SELECT count(*) FROM collaboration_events WHERE task_id=? AND kind='review'", (t["id"],)
        ).fetchone()[0]
        assert review_events == 1


@pytest.mark.parametrize("fail_hook", ["_save_evidence", "_event"])
def test_mid_transaction_fault_rolls_back_all_review_writes(tmp_path, monkeypatch, fail_hook):
    hub, c, p, t, a = _setup_pending(tmp_path)
    with closing(hub):
        base_ver = t["state_version"]
        decision = ReviewDecision(
            a["id"], 1, "code-v1", "changes_requested", "needs fix", ("test",), "rev-fault"
        )

        def boom(*args, **kwargs):
            raise RuntimeError("injected failure")

        monkeypatch.setattr(c, fail_hook, boom)
        with pytest.raises(RuntimeError, match="injected failure"):
            c.record_review(p, t["id"], decision, base_ver)

        assert hub.db.execute("SELECT count(*) FROM collaboration_reviews").fetchone()[0] == 0
        assert (
            hub.db.execute("SELECT count(*) FROM collaboration_evidence WHERE kind='review'").fetchone()[0]
            == 0
        )
        assert (
            hub.db.execute(
                "SELECT count(*) FROM collaboration_events WHERE task_id=? AND kind='review'", (t["id"],)
            ).fetchone()[0]
            == 0
        )
        after = c.get_task(p, t["id"])
        assert after["review_state"] == "pending"
        assert after["state_version"] == base_ver
