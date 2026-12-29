"""Pure capture contracts, deterministic event IDs, and cursor compatibility rules."""

from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path


@dataclass(frozen=True)
class AdapterSource:
    """Device-level or project-scoped log source consumed by a CaptureAdapter."""

    agent_id: str
    path: str
    source_id: str = ""
    project_id: str | None = None
    enabled: bool = True
    project_filter: tuple[str, ...] | None = None
    authorized_root: str | None = None
    root_identity: str | None = None
    options: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ProjectHint:
    """Project correlation metadata returned when resolving a session."""

    cwd: str = ""
    workspace_path: str = ""
    candidate_paths: tuple[str, ...] = ()
    confidence: str = "missing"  # "exact" | "ambiguous" | "missing"
    diagnostic: str = ""


@dataclass(frozen=True)
class SessionRef:
    """Stable reference to one logical session/transcript discovered under a source."""

    agent_id: str
    source_key: str
    path: str
    native_session_id: str = ""
    parent_session_id: str = ""
    kind: str = "main"
    agent_label: str = ""
    compressed: bool = False
    physical_path: str = ""
    hint: ProjectHint = field(default_factory=ProjectHint)


@dataclass(frozen=True)
class WatchSpec:
    """File-watching hints exposed by a CaptureAdapter for P3 shared scheduling."""

    agent_id: str
    root: str
    include_globs: tuple[str, ...] = ("*.jsonl",)
    ignore_dirs: tuple[str, ...] = ()
    supports_archives: bool = False
    exclude_if_sibling: tuple[tuple[str, str], ...] = ()

    def matches_path(self, candidate: str | Path, *, sibling_exists=None) -> bool:
        """Return True if candidate matches watch globs and is not shadowed by a sibling file."""
        path = Path(candidate)
        name = path.name
        if not any(fnmatch(name, pat) for pat in self.include_globs):
            return False
        for target_name, sibling_name in self.exclude_if_sibling:
            if name == target_name:
                if sibling_exists is not None:
                    if sibling_exists(path.parent / sibling_name):
                        return False
                elif (path.parent / sibling_name).is_file():
                    return False
        return True


@dataclass(frozen=True)
class CapturedEvent:
    """Normalized event emitted by a CaptureAdapter batch read."""

    agent_id: str
    source_key: str
    native_session_id: str
    event_id: str
    source_order: int
    role: str
    kind: str
    content: str
    timestamp: str | None = None
    cwd: str = ""
    native_event_id: str = ""
    parent_session_id: str = ""
    agent_label: str = ""
    evidence: dict = field(default_factory=dict)
    source_ref: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Checkpoint:
    """Opaque adapter-owned cursor plus version metadata."""

    source_key: str
    adapter_id: str
    cursor_version: int
    offset: int = 0
    generation: int = 0
    prefix_hash: str = ""
    identity: str = ""
    cursor: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ReadBatch:
    """Bounded read output. Callers advance checkpoint only after durable persistence."""

    events: tuple[CapturedEvent, ...]
    candidate_checkpoint: Checkpoint
    has_more: bool = False
    diagnostics: tuple[dict, ...] = ()


def stable_event_id(
    source_key: str,
    generation: int,
    record_offset: int,
    line_index: int,
    native_id: str = "",
) -> str:
    """Return native_id when present, else a deterministic position-based ID (never text hash)."""
    if native_id:
        return native_id
    return f"source:{source_key}:g{generation}:off{record_offset}:i{line_index}"


def check_cursor_compatibility(
    existing: Checkpoint | None,
    current_version: int,
    compatible_versions: tuple[int, ...],
) -> tuple[bool, str]:
    """Check whether an existing checkpoint can resume cleanly under the current adapter."""
    if existing is None:
        return True, "compatible"
    if existing.cursor_version in compatible_versions:
        return True, "compatible"
    return False, "rebuild_required"
