"""Persistence and evidence query ports for the handoff bounded context."""

from __future__ import annotations

from typing import Protocol

from ..domain.models import StructuredHandoff


class HandoffStorePort(Protocol):
    """Port abstracting local storage and project-scoped evidence retrieval."""

    def require_enabled_project(self, project_id: str) -> dict: ...

    def get_legacy_handoff(self, handoff_id: str, project_id: str, *, max_chars: int = 12000) -> dict: ...

    def save_structured_handoff(self, handoff: StructuredHandoff) -> dict: ...

    def load_structured_handoff(self, handoff_id: str, project_id: str) -> StructuredHandoff | None: ...

    def get_workspace_state(self, project_id: str, task_id: str | None = None) -> dict: ...

    def read_evidence_batch(
        self,
        project_id: str,
        handoff_id: str,
        evidence_refs: tuple[str, ...],
        *,
        max_chars: int = 12000,
    ) -> dict: ...
