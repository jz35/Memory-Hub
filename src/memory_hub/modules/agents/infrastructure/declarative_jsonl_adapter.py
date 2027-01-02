"""Read-only CaptureAdapter backed by a validated declarative version-1 JSONL config."""

import json
from pathlib import Path

from ..domain.capabilities import AgentDescriptor
from ..domain.contracts import (
    AdapterSource,
    CapturedEvent,
    Checkpoint,
    ProjectHint,
    ReadBatch,
    SessionRef,
    stable_event_id,
)
from ..domain.declarative_jsonl import (
    CompiledJsonlConfig,
    extract_jsonl_record,
    validate_declarative_jsonl_config,
)
from .jsonl_reader import BaseCaptureAdapter, discover_root_sources, iter_safe_jsonl_files
from .legacy_compat import legacy_source_key


class DeclarativeJsonlCaptureAdapter(BaseCaptureAdapter):
    """Strictly declarative, read-only JSONL capture adapter (no arbitrary scripts or shell)."""

    cursor_version = 1
    compatible_cursor_versions = (1,)

    def __init__(self, config: CompiledJsonlConfig | dict) -> None:
        self.config = (
            config
            if isinstance(config, CompiledJsonlConfig)
            else validate_declarative_jsonl_config(config)
        )
        super().__init__(record_limit=self.config.max_record_bytes)
        self.descriptor = AgentDescriptor(
            agent_id=self.config.agent_id,
            display_name=self.config.name,
            experimental=False,
            supported_capabilities=frozenset({"capture"}),
            description="Declarative JSONL read-only source",
        )

    def discover(self, roots: tuple[str, ...] = ()) -> tuple[AdapterSource, ...]:
        return discover_root_sources(
            self.config.agent_id, roots or (self.config.root,), require_dir=True
        )

    def enumerate(self, source: AdapterSource) -> tuple[SessionRef, ...]:
        files = iter_safe_jsonl_files(Path(source.path).resolve(), max_files=self.config.max_files)
        return tuple(
            SessionRef(
                agent_id=self.config.agent_id,
                source_key=legacy_source_key(self.config.agent_id, path),
                path=str(path),
                physical_path=str(path),
                hint=ProjectHint(confidence="missing", diagnostic="resolved_per_record"),
            )
            for path in files
        )

    def read(
        self,
        source: AdapterSource,
        session: SessionRef,
        checkpoint: Checkpoint | None = None,
        *,
        max_bytes: int = 512 * 1024,
    ) -> ReadBatch:
        _path, _root, stat, identity, offset, generation, records, diagnostics, end, prefix_hash_hex, hit_eof = (
            self._scan_simple_jsonl(
                source,
                session,
                checkpoint,
                max_bytes=max_bytes,
                drain_oversized=False,
                escape_error="declarative JSONL path escaped its root",
            )
        )
        events: list[CapturedEvent] = []
        for start, raw in records:
            try:
                decoded = json.loads(raw.decode("utf-8-sig"))
                extracted = extract_jsonl_record(decoded, self.config)
            except (ValueError, RecursionError) as exc:
                diagnostics.append({"code": "invalid_transcript", "offset": start, "detail": str(exc)})
                continue
            if extracted is None:
                continue
            eid = stable_event_id(
                session.source_key,
                generation,
                start,
                0,
                native_id=extracted["native_id"],
            )
            events.append(
                CapturedEvent(
                    agent_id=self.config.agent_id,
                    source_key=session.source_key,
                    native_session_id=extracted["session_id"],
                    event_id=eid,
                    source_order=start,
                    role=extracted["role"],
                    kind="message",
                    content=extracted["text"],
                    timestamp=extracted["timestamp"],
                    cwd=extracted["cwd"],
                    native_event_id=extracted["native_id"],
                    source_ref={"path": session.path, "offset": start},
                )
            )

        finished = hit_eof or end == stat.st_size
        candidate = Checkpoint(
            source_key=session.source_key,
            adapter_id=self.config.agent_id,
            cursor_version=self.cursor_version,
            offset=end,
            generation=generation,
            prefix_hash=prefix_hash_hex,
            identity=identity,
            cursor={"finished": finished},
        )
        return ReadBatch(
            events=tuple(events),
            candidate_checkpoint=candidate,
            has_more=(not finished) and (end - offset >= max_bytes),
            diagnostics=tuple(diagnostics),
        )
