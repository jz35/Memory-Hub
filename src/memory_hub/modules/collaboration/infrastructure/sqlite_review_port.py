"""SQLite adapter implementing ReviewStorePort over the shared HubStore transaction."""

from collections.abc import Callable
from typing import TypeVar

from ....collaboration_models import ReviewDecision
from ....common import utcnow
from ..domain.review import ReviewTarget, ReviewTransition

T = TypeVar("T")


class SqliteReviewPort:
    """Adapts existing Collaboration storage to ReviewStorePort without changing schema or locking."""

    def __init__(self, collaboration) -> None:
        self.c = collaboration

    def run_in_transaction(self, fn: Callable[[], T]) -> T:
        with self.c.store.transaction():
            return fn()

    def require_task_scope(self, project_id: str, task_id: str) -> None:
        self.c._task(project_id, task_id)

    def find_existing_review(self, review_id: str) -> dict | None:
        row = self.c._sql(
            "SELECT task_id, decision FROM collaboration_reviews WHERE id=?",
            review_id,
        ).fetchone()
        return dict(row) if row is not None else None

    def load_public_task(self, project_id: str, task_id: str) -> dict:
        return self.c._public(self.c._task(project_id, task_id))

    def load_review_target(self, project_id: str, task_id: str) -> ReviewTarget:
        # Re-read inside the active transaction so authorize() side effects (such as
        # automatic review time charging in review_queue.finish) are visible to domain rules.
        task = self.c._task(project_id, task_id)
        row, policy = self.c._current(project_id, task)
        spec = self.c._spec(task)
        return ReviewTarget(
            project_id=project_id,
            task_id=task_id,
            state=task["state"],
            state_version=task["state_version"],
            revision=task["revision"],
            attempt_id=task["attempt_id"],
            code_digest=task["code_digest"],
            review_state=task["review_state"],
            wait_reason=task["wait_reason"],
            readonly=bool(task["readonly"]),
            rework_count=task["rework_count"],
            execution_seconds=task["execution_seconds"],
            spec_rework_limit=spec["rework_limit"],
            grant_id=task["grant_id"],
            policy_grant_id=row["grant_id"],
            policy_mode=policy.mode,
            policy_auto_accept=bool(policy.auto_accept),
            policy_rework_limit=policy.rework_limit,
            policy_total_seconds=policy.total_seconds,
            cancel_requested=bool(task["cancel_requested"]),
            stop_requested=bool(task["stop_requested"]),
        )

    def persist_review_transition(
        self,
        project_id: str,
        task_id: str,
        expected_version: int,
        decision: ReviewDecision,
        encoded_decision: str,
        transition: ReviewTransition,
    ) -> dict:
        task = self.c._task(project_id, task_id, expected_version)
        self.c._sql(
            "INSERT INTO collaboration_reviews VALUES(?,?,?,?,?)",
            decision.review_id,
            task_id,
            task["attempt_id"],
            encoded_decision,
            utcnow(),
        )
        evidence = None
        if transition.evidence_findings:
            evidence, _ = self.c._save_evidence(task, "review", transition.evidence_findings, False)
        return self.c._update(
            task,
            "review",
            {"review_id": decision.review_id},
            evidence=evidence,
            **transition.task_changes,
        )
