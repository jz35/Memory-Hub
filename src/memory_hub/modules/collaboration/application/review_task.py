"""ReviewTask application use case."""

from collections.abc import Callable
from dataclasses import dataclass

from ....collaboration_models import ReviewDecision
from ..domain.review import (
    canonical_decision_payload,
    evaluate_review,
    evaluate_review_replay,
    validate_review_id,
)
from .ports import ReviewStorePort


@dataclass(frozen=True)
class ReviewTaskCommand:
    """Transport-neutral input for recording a collaboration task review."""

    project_id: str
    task_id: str
    decision: ReviewDecision
    expected_version: int
    authorize: Callable[[], None] | None = None
    validate_evidence_refs: Callable[[], None] | None = None


@dataclass(frozen=True)
class ReviewTaskResult:
    """Outcome of executing ReviewTaskCommand."""

    task: dict
    replayed: bool


class ReviewTaskUseCase:
    """Coordinates scope checks, replay idempotency, domain evaluation, and atomic persistence."""

    def __init__(self, port: ReviewStorePort) -> None:
        self.port = port

    def execute_with_status(self, command: ReviewTaskCommand) -> ReviewTaskResult:
        if not isinstance(command.decision, ReviewDecision):
            raise ValueError("invalid collaboration operation")
        validate_review_id(command.decision.review_id)

        def _run() -> ReviewTaskResult:
            self.port.require_task_scope(command.project_id, command.task_id)
            if command.authorize is not None:
                command.authorize()
            existing = self.port.find_existing_review(command.decision.review_id)
            if existing is not None:
                evaluate_review_replay(
                    existing["task_id"],
                    existing["decision"],
                    command.task_id,
                    command.decision,
                )
                return ReviewTaskResult(
                    task=self.port.load_public_task(command.project_id, command.task_id),
                    replayed=True,
                )
            if command.validate_evidence_refs is not None:
                command.validate_evidence_refs()
            target = self.port.load_review_target(command.project_id, command.task_id)
            transition = evaluate_review(target, command.decision, command.expected_version)
            encoded = canonical_decision_payload(command.decision)
            updated = self.port.persist_review_transition(
                command.project_id,
                command.task_id,
                command.expected_version,
                command.decision,
                encoded,
                transition,
            )
            return ReviewTaskResult(task=updated, replayed=False)

        return self.port.run_in_transaction(_run)

    def execute(self, command: ReviewTaskCommand) -> dict:
        return self.execute_with_status(command).task
