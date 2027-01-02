"""Split capability adapter protocols. Read-only sources implement only CaptureAdapter."""

from typing import Protocol

from ..domain.capabilities import AgentDescriptor
from ..domain.contracts import AdapterSource, Checkpoint, ProjectHint, ReadBatch, SessionRef, WatchSpec


class CaptureAdapter(Protocol):
    """Contract for discovering, enumerating, resolving, reading, and watching agent logs."""

    descriptor: AgentDescriptor
    cursor_version: int
    compatible_cursor_versions: tuple[int, ...]

    def discover(self, roots: tuple[str, ...] = ()) -> tuple[AdapterSource, ...]:
        """Probe candidate local sources without mutating client configuration."""

    def enumerate(self, source: AdapterSource) -> tuple[SessionRef, ...]:
        """Enumerate logical session transcripts inside source."""

    def resolve(self, source: AdapterSource, session: SessionRef) -> ProjectHint:
        """Resolve project attribution hints without silently guessing ambiguous matches."""

    def read(
        self,
        source: AdapterSource,
        session: SessionRef,
        checkpoint: Checkpoint | None = None,
        *,
        max_bytes: int = 512 * 1024,
    ) -> ReadBatch:
        """Read one bounded ordered batch and return a candidate checkpoint."""

    def watch_spec(self, source: AdapterSource) -> WatchSpec:
        """Return directory watch patterns and archive hints for scheduling."""


class RecallAdapter(Protocol):
    """Optional memory query port scoped strictly to authorized projects."""

    def recall(self, project_id: str, query: str, *, limit: int = 10) -> list[dict]: ...


class HandoffAdapter(Protocol):
    """Optional handoff delivery capability descriptor."""

    def describe_handoff_target(self) -> dict: ...


class ExecuteAdapter(Protocol):
    """Optional execution runner contract."""

    def probe(self, policy): ...
    def start(self, task, policy=None): ...
    def resume(self, task, session: str, policy=None): ...
    def cancel(self, run_id: str) -> None: ...


class ReviewAdapter(Protocol):
    """Optional review request contract reusing P1 review authorization rules."""

    def review(self, request: dict) -> dict: ...
