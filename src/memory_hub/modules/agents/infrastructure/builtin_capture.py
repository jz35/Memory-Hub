"""Migrated Codex, Claude Code, and Cursor capture adapters implementing CaptureAdapter."""

import hashlib
import json
import os
from pathlib import Path

from ....ingestion.adapters import (
    CURSOR_PARSER_VERSION,
    parse_claude_record,
    parse_cursor_text,
    parse_record,
    read_claude_cwd,
)
from ....ingestion.codex_archive import (
    archived_codex,
    discovery_candidate,
    logical_jsonl,
    open_transcript,
)
from ....ingestion.oversized_records import absolute_cwd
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
from .jsonl_reader import (
    BaseCaptureAdapter,
    check_boundary,
    fallback_session,
)
from .legacy_compat import legacy_source_key


def _iter_safe_files(root: Path, tool: str) -> list[Path]:
    if root.is_file():
        return [root] if not root.is_symlink() else []
    if not root.is_dir():
        return []
    found: list[Path] = []
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(
            d
            for d in dirs
            if not (Path(directory) / d).is_symlink()
            and not (tool == "claude" and d == "subagents")
            and (Path(directory) / d).resolve().is_relative_to(root)
        )
        for name in sorted(files):
            path = Path(directory) / name
            chosen = discovery_candidate(path, tool)
            if chosen is None:
                continue
            try:
                physical = chosen if chosen.is_file() else (archived_codex(chosen) if tool == "codex" else None)
                if (
                    physical is None
                    or physical.is_symlink()
                    or chosen.is_symlink()
                    or not chosen.resolve().is_relative_to(root)
                    or not physical.resolve().is_relative_to(root)
                ):
                    continue
                found.append(chosen)
            except OSError:
                continue
    return found


def _read_codex_header(path: Path, compressed: bool) -> dict:
    def _open():
        return open_transcript(path) if compressed else path.open("rb")

    info = {"session_id": "", "cwd": "", "parent_session_id": "", "kind": "main", "agent_label": ""}
    try:
        with _open() as fh:
            for _ in range(16):
                raw = fh.readline(128 * 1024)
                if not raw or not raw.endswith(b"\n"):
                    break
                if not raw.strip():
                    continue
                try:
                    event = parse_record("codex", raw.decode("utf-8-sig"))
                except (ValueError, RecursionError):
                    continue
                if event is None:
                    continue
                if event.session_id and not info["session_id"]:
                    info["session_id"] = event.session_id
                    info["parent_session_id"] = event.parent_session_id
                    info["kind"] = event.kind
                    info["agent_label"] = event.agent_label
                if event.cwd and not info["cwd"]:
                    info["cwd"] = event.cwd
                if info["session_id"] and info["cwd"]:
                    break
    except OSError:
        pass
    return info


class CodexCaptureAdapter(BaseCaptureAdapter):
    descriptor = AgentDescriptor(
        agent_id="codex",
        display_name="Codex",
        experimental=False,
        supported_capabilities=frozenset({"capture", "recall", "handoff", "execute", "review"}),
    )
    cursor_version = 1
    compatible_cursor_versions = (1,)

    def physical_path(self, path: Path) -> tuple[Path, bool]:
        if path.is_file() and not path.is_symlink():
            return path, False
        archived = archived_codex(path)
        if archived is not None:
            return archived, True
        return path, False

    def prepare_session(
        self,
        source: AdapterSource,
        path: Path,
        cp: dict,
        *,
        source_key: str = "",
    ) -> tuple[SessionRef, dict]:
        physical, compressed = self.physical_path(path)
        key = source_key or legacy_source_key("codex", path)
        sid = str(cp.get("session") or "") if cp else ""
        parent_id = ""
        kind = "main"
        agent_label = ""
        meta: dict = {}
        if path.suffix == ".jsonl" and not compressed and not cp.get("lineage_noted"):
            header = _read_codex_header(path, False)
            if header["session_id"]:
                sid = header["session_id"]
                parent_id = header["parent_session_id"]
                kind = header["kind"]
                agent_label = header["agent_label"]
                meta["note_session"] = True
            meta["checkpoint_fields"] = {"lineage_noted": True}
        return (
            SessionRef(
                agent_id="codex",
                source_key=key,
                path=str(path),
                native_session_id=sid,
                parent_session_id=parent_id,
                kind=kind,
                agent_label=agent_label,
                compressed=compressed,
                physical_path=str(physical),
            ),
            meta,
        )

    def fast_unchanged(self, path: Path, stat_result, cp: dict) -> bool:
        if path.suffix == ".jsonl" and not cp.get("lineage_noted"):
            return False
        return super().fast_unchanged(path, stat_result, cp)

    def can_skip_unchanged(self, source, session, stat, identity, cp, meta) -> bool:
        if session.compressed:
            same = (
                cp.get("storage") == "zstd"
                and cp.get("container_size") == stat.st_size
                and cp.get("container_mtime") == stat.st_mtime_ns
                and cp.get("container_identity") == identity
            )
            return bool(same and cp.get("archive_complete") and not cp.get("parser_refresh"))
        return super().can_skip_unchanged(source, session, stat, identity, cp, meta)

    def enumerate(self, source: AdapterSource) -> tuple[SessionRef, ...]:
        root = Path(source.path).resolve()
        files = [logical_jsonl(root)] if (root.suffix == ".zst" and root.name.endswith(".jsonl.zst")) else _iter_safe_files(root, "codex")
        sessions: list[SessionRef] = []
        for path in files:
            compressed = not path.is_file()
            physical = archived_codex(path) if compressed else path
            if physical is None:
                continue
            header = _read_codex_header(path, compressed)
            cwd = header["cwd"]
            hint = ProjectHint(
                cwd=cwd,
                workspace_path=cwd,
                candidate_paths=(cwd,) if cwd else (),
                confidence="exact" if cwd else "missing",
                diagnostic="" if cwd else "missing_cwd_metadata",
            )
            sessions.append(
                SessionRef(
                    agent_id="codex",
                    source_key=legacy_source_key("codex", path),
                    path=str(path),
                    native_session_id=header["session_id"] or fallback_session(path),
                    parent_session_id=header["parent_session_id"],
                    kind=header["kind"],
                    agent_label=header["agent_label"],
                    compressed=compressed,
                    physical_path=str(physical),
                    hint=hint,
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
        stop=None,
        prefix_hash_fn=None,
    ) -> ReadBatch:
        def _parse(raw: bytes) -> list:
            ev = parse_record("codex", raw.decode("utf-8-sig"))
            return [ev] if ev is not None else []

        return self._read_jsonl_batch(
            source, session, checkpoint, max_bytes=max_bytes, parse_line=_parse, allow_malformed_skip=False,
            stop=stop, prefix_hash_fn=prefix_hash_fn,
        )

    def watch_spec(self, source: AdapterSource) -> WatchSpec:
        return WatchSpec(
            agent_id="codex",
            root=str(Path(source.path).resolve()),
            include_globs=("*.jsonl", "*.jsonl.zst"),
            supports_archives=True,
        )


class ClaudeCaptureAdapter(BaseCaptureAdapter):
    descriptor = AgentDescriptor(
        agent_id="claude",
        display_name="Claude Code",
        experimental=False,
        supported_capabilities=frozenset({"capture", "recall", "handoff", "execute", "review"}),
    )
    cursor_version = 1
    compatible_cursor_versions = (1,)
    tracks_malformed_counts = True

    def malformed_warning_message(self, code: str = "invalid_transcript") -> str:
        return "已跳过无法解析的 Claude Code 日志记录。"

    def enumerate(self, source: AdapterSource) -> tuple[SessionRef, ...]:
        root = Path(source.path).resolve()
        sessions: list[SessionRef] = []
        for path in _iter_safe_files(root, "claude"):
            cwd, status = read_claude_cwd(path)
            hint = ProjectHint(
                cwd=cwd,
                workspace_path=cwd,
                candidate_paths=(cwd,) if cwd else (),
                confidence="exact" if status == "matched" else "missing",
                diagnostic="" if status == "matched" else status,
            )
            sessions.append(
                SessionRef(
                    agent_id="claude",
                    source_key=legacy_source_key("claude", path),
                    path=str(path),
                    native_session_id=fallback_session(path),
                    compressed=False,
                    physical_path=str(path),
                    hint=hint,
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
        stop=None,
        prefix_hash_fn=None,
    ) -> ReadBatch:
        return self._read_jsonl_batch(
            source,
            session,
            checkpoint,
            max_bytes=max_bytes,
            parse_line=parse_claude_record,
            allow_malformed_skip=True,
            stop=stop,
            prefix_hash_fn=prefix_hash_fn,
        )

    def watch_spec(self, source: AdapterSource) -> WatchSpec:
        return WatchSpec(
            agent_id="claude",
            root=str(Path(source.path).resolve()),
            include_globs=("*.jsonl",),
            ignore_dirs=("subagents",),
        )


class CursorCaptureAdapter(BaseCaptureAdapter):
    descriptor = AgentDescriptor(
        agent_id="cursor",
        display_name="Cursor",
        experimental=False,
        supported_capabilities=frozenset({"capture", "recall", "handoff"}),
    )
    cursor_version = CURSOR_PARSER_VERSION
    compatible_cursor_versions = (1, CURSOR_PARSER_VERSION)
    requires_cwd_for_shared_root = False

    def is_snapshot_path(self, path: Path) -> bool:
        return path.suffix == ".txt"

    def can_skip_unchanged(self, source, session, stat, identity, cp, meta) -> bool:
        if cp and cp.get("parser_version", 1) < self.cursor_version:
            return False
        return super().can_skip_unchanged(source, session, stat, identity, cp, meta)

    def caught_up_detail(self, path: Path) -> str:
        return "text export; no tool execution evidence in this format" if path.suffix == ".txt" else ""

    def enumerate(self, source: AdapterSource) -> tuple[SessionRef, ...]:
        root = Path(source.path).resolve()
        sessions: list[SessionRef] = []
        for path in _iter_safe_files(root, "cursor"):
            cwd = ""
            if path.suffix == ".jsonl":
                try:
                    with path.open("rb") as fh:
                        for _ in range(16):
                            raw = fh.readline(128 * 1024)
                            if not raw or not raw.endswith(b"\n"):
                                break
                            try:
                                obj = json.loads(raw.decode("utf-8-sig"))
                            except ValueError:
                                continue
                            if isinstance(obj, dict) and isinstance(obj.get("cwd"), str) and absolute_cwd(obj["cwd"]):
                                cwd = obj["cwd"]
                                break
                except OSError:
                    pass
            hint = ProjectHint(
                cwd=cwd,
                workspace_path=cwd,
                candidate_paths=(cwd,) if cwd else (),
                confidence="exact" if cwd else "missing",
                diagnostic="" if cwd else "missing_cwd_metadata",
            )
            sessions.append(
                SessionRef(
                    agent_id="cursor",
                    source_key=legacy_source_key("cursor", path),
                    path=str(path),
                    native_session_id=fallback_session(path),
                    compressed=False,
                    physical_path=str(path),
                    hint=hint,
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
        stop=None,
        prefix_hash_fn=None,
    ) -> ReadBatch:
        path = Path(session.path)
        if path.suffix == ".txt":
            return self._read_text_snapshot(source, session, checkpoint)

        def _parse(raw: bytes) -> list:
            ev = parse_record("cursor", raw.decode("utf-8-sig"))
            return [ev] if ev is not None else []

        return self._read_jsonl_batch(
            source, session, checkpoint, max_bytes=max_bytes, parse_line=_parse, allow_malformed_skip=False,
            stop=stop, prefix_hash_fn=prefix_hash_fn,
        )

    def _read_text_snapshot(
        self,
        source: AdapterSource,
        session: SessionRef,
        checkpoint: Checkpoint | None,
    ) -> ReadBatch:
        path = Path(session.path)
        check_boundary(source, path)
        stat = path.stat()
        if stat.st_size > self.record_limit:
            raise ValueError("Cursor text snapshot exceeds record limit; use JSONL or narrower export")
        text = path.read_text(encoding="utf-8-sig")
        raw = text.encode("utf-8")
        after = path.stat()
        if (stat.st_size, stat.st_mtime_ns, stat.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
            raise ValueError("snapshot changed during read; retry next scan")
        content_hash = hashlib.sha256(raw).hexdigest()
        identity = f"{stat.st_dev}:{stat.st_ino}"
        if (
            checkpoint is not None
            and checkpoint.cursor_version == self.cursor_version
            and checkpoint.cursor.get("content_hash") == content_hash
        ):
            return ReadBatch(events=(), candidate_checkpoint=checkpoint, has_more=False)
        parsed = parse_cursor_text(text)
        sid = fallback_session(path)
        events = tuple(
            CapturedEvent(
                agent_id="cursor",
                source_key=session.source_key,
                native_session_id=sid,
                event_id=stable_event_id(session.source_key, 0, idx, 0, native_id=ev.native_id),
                source_order=idx,
                role=ev.role,
                kind="message",
                content=ev.text,
                timestamp=ev.timestamp or None,
                native_event_id=ev.native_id,
                source_ref={"path": session.path, "snapshot_index": idx},
            )
            for idx, ev in enumerate(parsed)
        )
        candidate = Checkpoint(
            source_key=session.source_key,
            adapter_id="cursor",
            cursor_version=self.cursor_version,
            offset=len(raw),
            generation=0,
            prefix_hash=content_hash,
            identity=identity,
            cursor={"content_hash": content_hash, "snapshot": True, "finished": True},
        )
        return ReadBatch(events=events, candidate_checkpoint=candidate, has_more=False)

    def watch_spec(self, source: AdapterSource) -> WatchSpec:
        return WatchSpec(
            agent_id="cursor",
            root=str(Path(source.path).resolve()),
            include_globs=("*.jsonl", "*.txt"),
        )
