"""Application ports required by the ReviewTask use case."""

from collections.abc import Callable
from typing import Protocol, TypeVar

from ....collaboration_models import ReviewDecision
from ..domain.review import ReviewTarget, ReviewTransition

T = TypeVar("T")


class ReviewStorePort(Protocol):
    """Persistence and transactional boundary implemented by infrastructure adapters."""

    def run_in_transaction(self, fn: Callable[[], T]) -> T:
        """Execute fn atomically within one local write transaction."""

    def require_task_scope(self, project_id: str, task_id: str) -> None:
        """Ensure project is enabled and task belongs to project."""

    def find_existing_review(self, review_id: str) -> dict | None:
        """Return {'task_id': ..., 'decision': ...} if review_id already exists."""

    def load_public_task(self, project_id: str, task_id: str) -> dict:
        """Return the public task projection."""

    def load_review_target(self, project_id: str, task_id: str) -> ReviewTarget:
        """Verify current policy and load the fresh ReviewTarget snapshot."""

    def persist_review_transition(
        self,
        project_id: str,
        task_id: str,
        expected_version: int,
        decision: ReviewDecision,
        encoded_decision: str,
        transition: ReviewTransition,
    ) -> dict:
        """Atomically persist review record, optional findings evidence, task update, and event."""
