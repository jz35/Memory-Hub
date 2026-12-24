"""Public contract for the collaboration bounded context."""

from .application.review_task import ReviewTaskCommand, ReviewTaskResult, ReviewTaskUseCase
from .infrastructure.sqlite_review_port import SqliteReviewPort


def build_review_task_use_case(collaboration) -> ReviewTaskUseCase:
    """Assemble the ReviewTaskUseCase backed by the local SQLite Collaboration store."""
    return ReviewTaskUseCase(SqliteReviewPort(collaboration))


__all__ = [
    "ReviewTaskCommand",
    "ReviewTaskResult",
    "ReviewTaskUseCase",
    "build_review_task_use_case",
]
