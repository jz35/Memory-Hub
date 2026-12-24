"""Pure unit tests for the collaboration review domain rules (no SQLite or filesystem)."""

from dataclasses import replace

import pytest

from memory_hub.collaboration_models import ReviewDecision
from memory_hub.modules.collaboration.domain.review import (
    ReviewTarget,
    canonical_decision_payload,
    evaluate_review,
    evaluate_review_replay,
    validate_review_decision,
)


def _target(**overrides) -> ReviewTarget:
    base = dict(
        project_id="proj-1",
        task_id="task-1",
        state="active",
        state_version=3,
        revision=1,
        attempt_id="att-1",
        code_digest="digest-v1",
        review_state="pending",
        wait_reason=None,
        readonly=False,
        rework_count=0,
        execution_seconds=10,
        spec_rework_limit=None,
        grant_id="grant-task",
        policy_grant_id="grant-policy",
        policy_mode="legacy",
        policy_auto_accept=False,
        policy_rework_limit=2,
        policy_total_seconds=100,
        cancel_requested=False,
        stop_requested=False,
    )
    base.update(overrides)
    return ReviewTarget(**base)


def _decision(**overrides) -> ReviewDecision:
    base = dict(
        attempt_id="att-1",
        revision=1,
        code_digest="digest-v1",
        verdict="approved",
        findings="",
        validation_refs=("ev-1",),
        review_id="rev-1",
    )
    base.update(overrides)
    return ReviewDecision(**base)


def test_approved_legacy_and_readonly_transitions():
    res = evaluate_review(_target(policy_mode="legacy"), _decision(), 3)
    assert res.task_changes == {"review_state": "approved"}
    assert res.evidence_findings is None

    ro = evaluate_review(_target(policy_mode="semi", readonly=True), _decision(), 3)
    assert ro.task_changes == {"review_state": "approved"}


def test_approved_non_legacy_requires_accept_unless_scoped_auto_accept():
    waiting = evaluate_review(
        _target(policy_mode="semi", policy_auto_accept=False),
        _decision(),
        3,
    )
    assert waiting.task_changes == {"review_state": "approved", "wait_reason": "accept_changes"}

    mismatch_grant = evaluate_review(
        _target(policy_mode="autonomous", policy_auto_accept=True, grant_id="g1", policy_grant_id="g2"),
        _decision(),
        3,
    )
    assert mismatch_grant.task_changes == {"review_state": "approved", "wait_reason": "accept_changes"}

    auto = evaluate_review(
        _target(policy_mode="autonomous", policy_auto_accept=True, grant_id="g1", policy_grant_id="g1"),
        _decision(),
        3,
    )
    assert auto.task_changes == {"review_state": "approved"}


def test_changes_requested_rework_and_limits():
    decision = _decision(verdict="changes_requested", findings="fix boundary test")
    rework = evaluate_review(_target(), decision, 3)
    assert rework.task_changes == {
        "review_state": "changes_requested",
        "state": "authorized",
        "execution_state": "rework",
    }
    assert rework.evidence_findings == "fix boundary test"

    rework_limit = evaluate_review(_target(rework_count=2, policy_rework_limit=2), decision, 3)
    assert rework_limit.task_changes == {
        "review_state": "changes_requested",
        "wait_reason": "rework_limit",
    }

    spec_limit = evaluate_review(
        _target(rework_count=1, spec_rework_limit=1, policy_rework_limit=5), decision, 3
    )
    assert spec_limit.task_changes == {
        "review_state": "changes_requested",
        "wait_reason": "rework_limit",
    }

    exec_limit = evaluate_review(_target(execution_seconds=100, policy_total_seconds=100), decision, 3)
    assert exec_limit.task_changes == {
        "review_state": "changes_requested",
        "wait_reason": "execution_limit",
    }


@pytest.mark.parametrize(
    "target_override,decision_override,expected_version",
    [
        ({"state": "completed"}, {}, 3),
        ({"state": "cancelled"}, {}, 3),
        ({"cancel_requested": True}, {}, 3),
        ({"stop_requested": True}, {}, 3),
        ({"review_state": "approved"}, {}, 3),
        ({"wait_reason": "user_decision"}, {}, 3),
        ({}, {}, 2),
        ({}, {"revision": 2}, 3),
        ({}, {"attempt_id": "att-other"}, 3),
        ({}, {"code_digest": "digest-old"}, 3),
    ],
)
def test_evaluate_review_rejects_ineligible_targets(target_override, decision_override, expected_version):
    with pytest.raises(ValueError):
        evaluate_review(_target(**target_override), _decision(**decision_override), expected_version)


def test_validate_review_decision_and_secret_hygiene():
    with pytest.raises(ValueError):
        validate_review_decision(_decision(verdict="invalid"))
    with pytest.raises(ValueError):
        validate_review_decision(_decision(validation_refs=()))
    with pytest.raises(ValueError):
        validate_review_decision(_decision(verdict="changes_requested", findings="   "))
    with pytest.raises(ValueError):
        validate_review_decision(_decision(findings="api_key=sk-1234567890abcdefghij"))
    with pytest.raises(ValueError):
        validate_review_decision(_decision(review_id="bad id with spaces"))


def test_replay_matching_and_conflict():
    decision = _decision(verdict="changes_requested", findings="recheck")
    encoded = canonical_decision_payload(decision)
    evaluate_review_replay("task-1", encoded, "task-1", decision)
    with pytest.raises(ValueError, match="review conflict"):
        evaluate_review_replay("task-1", encoded, "task-2", decision)
    with pytest.raises(ValueError, match="review conflict"):
        evaluate_review_replay("task-1", encoded, "task-1", replace(decision, findings="changed"))
