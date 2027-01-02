"""CaptureAdapter wrapper for legacy custom_spec JSONL sources."""

from pathlib import Path

from ....ingestion.adapters import parse_custom_record
from ....ingestion.custom_sources import open_custom_log
from ..domain.capabilities import AgentDescriptor
from ..domain.contracts import AdapterSource, ProjectHint, SessionRef
from .jsonl_reader import (
    DEFAULT_RECORD_LIMIT,
    BaseCaptureAdapter,
    discover_root_sources,
    fallback_session,
    iter_safe_jsonl_files,
)
from .legacy_compat import legacy_source_key


class CustomSpecCaptureAdapter(BaseCaptureAdapter):
    """Wraps custom_sources specs behind the unified CaptureAdapter protocol."""

    cursor_version = 1
    compatible_cursor_versions = (1,)
    quarantine_on_rewrite = True
    tracks_malformed_counts = True
    allow_malformed_skip = True

    def __init__(self, agent_id: str, custom_spec: dict, *, record_limit: int = DEFAULT_RECORD_LIMIT) -> None:
        super().__init__(record_limit=record_limit)
        self.custom_spec = custom_spec
        self.descriptor = AgentDescriptor(
            agent_id=agent_id,
            display_name=custom_spec.get("source", {}).get("name", agent_id),
            experimental=False,
            supported_capabilities=frozenset({"capture"}),
            description="Custom declarative JSONL source",
        )

    def discover(self, roots: tuple[str, ...] = ()) -> tuple[AdapterSource, ...]:
        return discover_root_sources(
            self.descriptor.agent_id,
            roots,
            options_fn=lambda _: {"custom_spec": dict(self.custom_spec)},
        )

    def enumerate(self, source: AdapterSource) -> tuple[SessionRef, ...]:
        root = Path(source.path).resolve()
        if root.is_file():
            files = [root] if not root.is_symlink() else []
        else:
            files = iter_safe_jsonl_files(root)
        return tuple(
            SessionRef(
                agent_id=self.descriptor.agent_id,
                source_key=legacy_source_key(self.descriptor.agent_id, p),
                path=str(p),
                native_session_id=fallback_session(p),
                physical_path=str(p),
                hint=ProjectHint(confidence="missing", diagnostic="resolved_per_record"),
            )
            for p in files
        )

    def _jsonl_opener_factory(self, source: AdapterSource):
        return lambda path, _compressed: lambda: open_custom_log(
            path, Path(source.authorized_root), source.root_identity
        )

    def _parse_jsonl_line(self, raw: bytes) -> list:
        ev = parse_custom_record(raw, self.custom_spec)
        return [ev] if ev is not None else []
