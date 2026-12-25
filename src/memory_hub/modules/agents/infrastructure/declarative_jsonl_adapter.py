"""Read-only CaptureAdapter backed by a validated declarative version-1 JSONL config."""

import hashlib
import json
import os
from pathlib import Path

from ..domain.capabilities import AgentDescriptor
from ..domain.contracts import (
    AdapterSource,
    CapturedEvent,
    Checkpoint,
    ProjectHint,
    ReadBatch,
    SessionRef,
    WatchSpec,
    stable_event_id,
)
from ..domain.declarative_jsonl import (
    CompiledJsonlConfig,
    extract_jsonl_record,
    validate_declarative_jsonl_config,
)
from .legacy_compat import legacy_source_key


class DeclarativeJsonlCaptureAdapter:
    """Strictly declarative, read-only JSONL capture adapter (no arbitrary scripts or shell)."""

    cursor_version = 1
    compatible_cursor_versions = (1,)

    def __init__(self, config: CompiledJsonlConfig | dict) -> None:
        self.config = (
            config
            if isinstance(config, CompiledJsonlConfig)
            else validate_declarative_jsonl_config(config)
        )
        self.descriptor = AgentDescriptor(
            agent_id=self.config.agent_id,
            display_name=self.config.name,
            experimental=False,
            supported_capabilities=frozenset({"capture"}),
            description="Declarative JSONL read-only source",
        )

    def discover(self, roots: tuple[str, ...] = ()) -> tuple[AdapterSource, ...]:
        candidates = roots or (self.config.root,)
        out: list[AdapterSource] = []
        for raw in candidates:
            path = Path(raw)
            if path.is_dir() and not path.is_symlink():
                out.append(
                    AdapterSource(
                        agent_id=self.config.agent_id,
                        path=str(path.resolve()),
                        source_id=legacy_source_key(self.config.agent_id, path),
                    )
                )
        return tuple(out)

    def enumerate(self, source: AdapterSource) -> tuple[SessionRef, ...]:
        root = Path(source.path).resolve()
        if not root.is_dir() or root.is_symlink():
            return ()
        sessions: list[SessionRef] = []
        pending = [root]
        seen_files = 0
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in sorted(entries, key=lambda e: e.name):
                    path = Path(entry.path)
                    is_junction = getattr(entry, "is_junction", None)
                    if (
                        entry.is_symlink()
                        or (is_junction is not None and is_junction())
                        or path.resolve() != path
                        or not path.is_relative_to(root)
                    ):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(path)
                    elif path.suffix == ".jsonl" and entry.is_file(follow_symlinks=False):
                        seen_files += 1
                        if seen_files > self.config.max_files:
                            raise ValueError(f"source exceeds max_files limit ({self.config.max_files})")
                        sessions.append(
                            SessionRef(
                                agent_id=self.config.agent_id,
                                source_key=legacy_source_key(self.config.agent_id, path),
                                path=str(path),
                                physical_path=str(path),
                                hint=ProjectHint(
                                    confidence="missing",
                                    diagnostic="resolved_per_record",
                                ),
                            )
                        )
        return tuple(sessions)

    def resolve(self, source: AdapterSource, session: SessionRef) -> ProjectHint:
        return session.hint

    def read(
        self,
        source: AdapterSource,
        session: SessionRef,
        checkpoint: Checkpoint | None = None,
        *,
        max_bytes: int = 512 * 1024,
    ) -> ReadBatch:
        path = Path(session.path)
        root = Path(source.path).resolve()
        if path.is_symlink() or not path.resolve().is_relative_to(root) or not path.is_file():
            raise ValueError("declarative JSONL path escaped its root")

        stat = path.stat()
        identity = f"{stat.st_dev}:{stat.st_ino}"
        offset = checkpoint.offset if (checkpoint is not None and checkpoint.identity == identity) else 0
        generation = checkpoint.generation if checkpoint is not None else 0
        if stat.st_size < offset:
            offset = 0
            generation += 1

        events: list[CapturedEvent] = []
        diagnostics: list[dict] = []
        consumed = hashlib.sha256()
        end = offset
        hit_eof = False
        with path.open("rb") as fh:
            remaining = offset
            while remaining:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                consumed.update(chunk)
                remaining -= len(chunk)
            while end - offset < max_bytes:
                start = fh.tell()
                raw = fh.readline(self.config.max_record_bytes + 1)
                if not raw:
                    hit_eof = True
                    break
                if len(raw) > self.config.max_record_bytes:
                    diagnostics.append({"code": "oversized_record", "offset": start})
                    break
                if not raw.endswith(b"\n"):
                    break
                consumed.update(raw)
                end = fh.tell()
                if not raw.strip():
                    continue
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
            prefix_hash=consumed.hexdigest(),
            identity=identity,
            cursor={"finished": finished},
        )
        return ReadBatch(
            events=tuple(events),
            candidate_checkpoint=candidate,
            has_more=(not finished) and (end - offset >= max_bytes),
            diagnostics=tuple(diagnostics),
        )

    def watch_spec(self, source: AdapterSource) -> WatchSpec:
        return WatchSpec(
            agent_id=self.config.agent_id,
            root=str(Path(source.path).resolve()),
            include_globs=("*.jsonl",),
        )
