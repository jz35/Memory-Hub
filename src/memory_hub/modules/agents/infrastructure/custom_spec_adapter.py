"""CaptureAdapter wrapper for legacy custom_spec JSONL sources."""

import os
from pathlib import Path

from ....ingestion.adapters import parse_custom_record
from ....ingestion.custom_sources import open_custom_log
from ..domain.capabilities import AgentDescriptor
from ..domain.contracts import (
    AdapterSource,
    Checkpoint,
    ProjectHint,
    ReadBatch,
    SessionRef,
    WatchSpec,
)
from .jsonl_reader import DEFAULT_RECORD_LIMIT, fallback_session, read_jsonl_batch
from .legacy_compat import legacy_source_key


class CustomSpecCaptureAdapter:
    """Wraps custom_sources specs behind the unified CaptureAdapter protocol."""

    cursor_version = 1
    compatible_cursor_versions = (1,)

    def __init__(self, agent_id: str, custom_spec: dict, *, record_limit: int = DEFAULT_RECORD_LIMIT) -> None:
        self.custom_spec = custom_spec
        self.record_limit = record_limit
        self.descriptor = AgentDescriptor(
            agent_id=agent_id,
            display_name=custom_spec.get("source", {}).get("name", agent_id),
            experimental=False,
            supported_capabilities=frozenset({"capture"}),
            description="Custom declarative JSONL source",
        )

    def discover(self, roots: tuple[str, ...] = ()) -> tuple[AdapterSource, ...]:
        return tuple(
            AdapterSource(
                agent_id=self.descriptor.agent_id,
                path=str(Path(raw).resolve()),
                source_id=legacy_source_key(self.descriptor.agent_id, raw),
                options={"custom_spec": dict(self.custom_spec)},
            )
            for raw in roots
            if Path(raw).exists() and not Path(raw).is_symlink()
        )

    def enumerate(self, source: AdapterSource) -> tuple[SessionRef, ...]:
        root = Path(source.path).resolve()
        if root.is_file():
            files = [root] if not root.is_symlink() else []
        elif root.is_dir():
            files = []
            for directory, dirs, names in os.walk(root, followlinks=False):
                dirs[:] = sorted(d for d in dirs if not (Path(directory) / d).is_symlink())
                for name in sorted(names):
                    p = Path(directory) / name
                    if p.is_file() and not p.is_symlink() and p.suffix == ".jsonl" and p.resolve().is_relative_to(root):
                        files.append(p)
        else:
            files = []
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

    def resolve(self, source: AdapterSource, session: SessionRef) -> ProjectHint:
        return session.hint

    def read(
        self,
        source: AdapterSource,
        session: SessionRef,
        checkpoint: Checkpoint | None = None,
        *,
        max_bytes: int = 512 * 1024,
        stop=None,
        prefix_hash_fn=None,
    ) -> ReadBatch:
        def _opener(path: Path, _compressed: bool):
            return lambda: open_custom_log(path, Path(source.authorized_root), source.root_identity)

        def _parse(raw: bytes) -> list:
            ev = parse_custom_record(raw, self.custom_spec)
            return [ev] if ev is not None else []

        return read_jsonl_batch(
            agent_id=self.descriptor.agent_id,
            cursor_version=self.cursor_version,
            compatible_cursor_versions=self.compatible_cursor_versions,
            record_limit=self.record_limit,
            source=source,
            session=session,
            checkpoint=checkpoint,
            max_bytes=max_bytes,
            parse_line=_parse,
            allow_malformed_skip=True,
            opener_factory=_opener,
            stop=stop,
            prefix_hash_fn=prefix_hash_fn,
        )

    def watch_spec(self, source: AdapterSource) -> WatchSpec:
        return WatchSpec(
            agent_id=self.descriptor.agent_id,
            root=str(Path(source.path).resolve()),
            include_globs=("*.jsonl",),
        )
