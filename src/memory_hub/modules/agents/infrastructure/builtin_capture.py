"""Migrated Codex, Claude Code, and Cursor capture adapters implementing CaptureAdapter."""

from collections.abc import Callable
import hashlib
import json
import os
from pathlib import Path

from ....ingestion.adapters import (
    CURSOR_PARSER_VERSION,
    parse_claude_record,
    parse_cursor_text,
    parse_record,
)
from ....ingestion.codex_archive import (
    archived_codex,
    discovery_candidate,
    logical_jsonl,
    open_transcript,
    prefix_digest,
)
from ....ingestion.discovery import read_claude_cwd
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
    check_cursor_compatibility,
    stable_event_id,
)
from .legacy_compat import legacy_source_key

DEFAULT_RECORD_LIMIT = 4 * 1024 * 1024


def _fallback_session(path: Path) -> str:
    return f"{path.stem}:{hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:12]}"


def _prefix_hash(opener: Callable, count: int) -> str:
    digest = hashlib.sha256()
    with opener() as fh:
        remaining = count
        while remaining:
            chunk = fh.read(min(65536, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def _check_boundary(source: AdapterSource, path: Path) -> None:
    if source.authorized_root:
        allowed = Path(source.authorized_root)
        st = allowed.stat()
        if (
            f"{st.st_dev}:{st.st_ino}" != source.root_identity
            or not path.resolve().is_relative_to(allowed)
            or path.is_symlink()
        ):
            raise ValueError("source left its authorized root")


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


class _BaseJsonlCaptureAdapter:
    descriptor: AgentDescriptor
    cursor_version: int = 1
    compatible_cursor_versions: tuple[int, ...] = (1,)

    def __init__(self, record_limit: int = DEFAULT_RECORD_LIMIT) -> None:
        self.record_limit = record_limit

    def discover(self, roots: tuple[str, ...] = ()) -> tuple[AdapterSource, ...]:
        discovered: list[AdapterSource] = []
        for raw in roots:
            path = Path(raw)
            if path.exists() and not path.is_symlink():
                discovered.append(
                    AdapterSource(
                        agent_id=self.descriptor.agent_id,
                        path=str(path.resolve()),
                        source_id=legacy_source_key(self.descriptor.agent_id, path),
                    )
                )
        return tuple(discovered)

    def _read_jsonl_batch(
        self,
        source: AdapterSource,
        session: SessionRef,
        checkpoint: Checkpoint | None,
        *,
        max_bytes: int,
        parse_line: Callable[[bytes], list],
        allow_malformed_skip: bool,
    ) -> ReadBatch:
        agent_id = self.descriptor.agent_id
        path = Path(session.path)
        _check_boundary(source, path)
        compressed = session.compressed
        physical = Path(session.physical_path) if (compressed and session.physical_path) else path
        if compressed and not session.physical_path:
            found = archived_codex(path) if agent_id == "codex" else None
            if found is None:
                raise FileNotFoundError(path)
            physical = found
        if not physical.is_file():
            raise FileNotFoundError(path)
        if compressed:
            _check_boundary(source, physical)

        def _open():
            return open_transcript(path) if compressed else path.open("rb")

        stat = physical.stat()
        identity = f"{stat.st_dev}:{stat.st_ino}"

        compatible, _ = check_cursor_compatibility(
            checkpoint, self.cursor_version, self.compatible_cursor_versions
        )
        cp = checkpoint if (checkpoint is not None and compatible) else None
        offset = cp.offset if cp is not None else 0
        generation = cp.generation if cp is not None else 0
        prev_cursor = dict(cp.cursor) if cp is not None else {}

        if offset:
            if compressed:
                digest, complete = prefix_digest(_open, offset)
                rewritten = (not complete) or digest != (cp.prefix_hash if cp else "")
            else:
                rewritten = (
                    stat.st_size < offset
                    or (cp is not None and cp.identity != identity)
                    or _prefix_hash(_open, offset) != (cp.prefix_hash if cp else "")
                )
        else:
            rewritten = False

        if rewritten:
            offset = 0
            generation += 1
            prev_cursor = {}

        context = {
            "session": str(prev_cursor.get("session") or _fallback_session(path)) if offset else _fallback_session(path),
            "cwd": str(prev_cursor.get("cwd") or "") if offset else "",
            "session_known": bool(prev_cursor.get("session_known", True)) if offset else True,
            "cwd_known": bool(prev_cursor.get("cwd_known", True)) if offset else True,
        }

        events: list[CapturedEvent] = []
        diagnostics: list[dict] = []
        end = offset
        consumed = hashlib.sha256()
        hit_eof = False

        with _open() as fh:
            remaining = offset
            while remaining:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    raise ValueError("source shortened during read")
                consumed.update(chunk)
                remaining -= len(chunk)
            if offset and cp is not None and consumed.hexdigest() != cp.prefix_hash:
                raise ValueError("consumed prefix changed during read")

            while end - offset < max_bytes:
                start = fh.tell()
                raw = fh.readline(self.record_limit + 1)
                if not raw:
                    hit_eof = True
                    break
                if len(raw) > self.record_limit:
                    diagnostics.append({"code": "oversized_record", "offset": start})
                    break
                if not raw.endswith(b"\n"):
                    break
                consumed.update(raw)
                end = fh.tell()
                if not raw.strip():
                    continue
                try:
                    parsed = parse_line(raw)
                except (ValueError, RecursionError) as exc:
                    if allow_malformed_skip:
                        diagnostics.append(
                            {"code": "invalid_transcript", "offset": start, "detail": str(exc)}
                        )
                        continue
                    raise
                for line_idx, ev in enumerate(parsed):
                    if ev.session_id and (context["session_known"] or "\0" not in ev.session_id):
                        context["session"] = ev.session_id
                        context["session_known"] = True
                    if ev.cwd and (context["cwd_known"] or absolute_cwd(ev.cwd)):
                        context["cwd"] = ev.cwd
                        context["cwd_known"] = True
                    if ev.role != "metadata":
                        if context["session_known"] and context["cwd_known"]:
                            eid = stable_event_id(
                                session.source_key,
                                generation,
                                start,
                                line_idx,
                                native_id=ev.native_id,
                            )
                            events.append(
                                CapturedEvent(
                                    agent_id=agent_id,
                                    source_key=session.source_key,
                                    native_session_id=context["session"],
                                    event_id=eid,
                                    source_order=start,
                                    role=ev.role,
                                    kind=ev.kind or "message",
                                    content=ev.text,
                                    timestamp=ev.timestamp or None,
                                    cwd=context["cwd"],
                                    native_event_id=ev.native_id,
                                    parent_session_id=ev.parent_session_id,
                                    agent_label=ev.agent_label,
                                    evidence=dict(ev.evidence),
                                    source_ref={"path": session.path, "offset": start, "line_index": line_idx},
                                )
                            )
                        else:
                            diagnostics.append({"code": "uncertain_context", "offset": start})

        read_hash = consumed.hexdigest()
        finished = hit_eof if compressed else end == stat.st_size
        more = (not finished) and (end - offset >= max_bytes)
        new_cursor = {
            **context,
            "finished": finished,
            **({"storage": "zstd", "archive_complete": finished} if compressed else {}),
        }
        candidate = Checkpoint(
            source_key=session.source_key,
            adapter_id=agent_id,
            cursor_version=self.cursor_version,
            offset=end,
            generation=generation,
            prefix_hash=read_hash,
            identity=identity,
            cursor=new_cursor,
        )
        return ReadBatch(
            events=tuple(events),
            candidate_checkpoint=candidate,
            has_more=more,
            diagnostics=tuple(diagnostics),
        )


class CodexCaptureAdapter(_BaseJsonlCaptureAdapter):
    descriptor = AgentDescriptor(
        agent_id="codex",
        display_name="Codex",
        experimental=False,
        supported_capabilities=frozenset({"capture", "recall", "handoff", "execute", "review"}),
    )
    cursor_version = 1
    compatible_cursor_versions = (1,)

    def enumerate(self, source: AdapterSource) -> tuple[SessionRef, ...]:
        root = Path(source.path).resolve()
        if root.suffix == ".zst" and root.name.endswith(".jsonl.zst"):
            files = [logical_jsonl(root)]
        else:
            files = _iter_safe_files(root, "codex")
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
                    native_session_id=header["session_id"] or _fallback_session(path),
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
    ) -> ReadBatch:
        def _parse(raw: bytes) -> list:
            ev = parse_record("codex", raw.decode("utf-8-sig"))
            return [ev] if ev is not None else []

        return self._read_jsonl_batch(
            source, session, checkpoint, max_bytes=max_bytes, parse_line=_parse, allow_malformed_skip=False
        )

    def watch_spec(self, source: AdapterSource) -> WatchSpec:
        return WatchSpec(
            agent_id="codex",
            root=str(Path(source.path).resolve()),
            include_globs=("*.jsonl", "*.jsonl.zst"),
            supports_archives=True,
        )


class ClaudeCaptureAdapter(_BaseJsonlCaptureAdapter):
    descriptor = AgentDescriptor(
        agent_id="claude",
        display_name="Claude Code",
        experimental=False,
        supported_capabilities=frozenset({"capture", "recall", "handoff", "execute", "review"}),
    )
    cursor_version = 1
    compatible_cursor_versions = (1,)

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
                    native_session_id=_fallback_session(path),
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
    ) -> ReadBatch:
        return self._read_jsonl_batch(
            source,
            session,
            checkpoint,
            max_bytes=max_bytes,
            parse_line=parse_claude_record,
            allow_malformed_skip=True,
        )

    def watch_spec(self, source: AdapterSource) -> WatchSpec:
        return WatchSpec(
            agent_id="claude",
            root=str(Path(source.path).resolve()),
            include_globs=("*.jsonl",),
            ignore_dirs=("subagents",),
        )


class CursorCaptureAdapter(_BaseJsonlCaptureAdapter):
    descriptor = AgentDescriptor(
        agent_id="cursor",
        display_name="Cursor",
        experimental=False,
        supported_capabilities=frozenset({"capture", "recall", "handoff"}),
    )
    cursor_version = CURSOR_PARSER_VERSION
    compatible_cursor_versions = (1, CURSOR_PARSER_VERSION)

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
                    native_session_id=_fallback_session(path),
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
    ) -> ReadBatch:
        path = Path(session.path)
        if path.suffix == ".txt":
            return self._read_text_snapshot(source, session, checkpoint)

        def _parse(raw: bytes) -> list:
            ev = parse_record("cursor", raw.decode("utf-8-sig"))
            return [ev] if ev is not None else []

        return self._read_jsonl_batch(
            source, session, checkpoint, max_bytes=max_bytes, parse_line=_parse, allow_malformed_skip=False
        )

    def _read_text_snapshot(
        self,
        source: AdapterSource,
        session: SessionRef,
        checkpoint: Checkpoint | None,
    ) -> ReadBatch:
        path = Path(session.path)
        _check_boundary(source, path)
        raw = path.read_bytes()
        content_hash = hashlib.sha256(raw).hexdigest()
        stat = path.stat()
        identity = f"{stat.st_dev}:{stat.st_ino}"
        if (
            checkpoint is not None
            and checkpoint.cursor_version == self.cursor_version
            and checkpoint.cursor.get("content_hash") == content_hash
        ):
            return ReadBatch(events=(), candidate_checkpoint=checkpoint, has_more=False)
        parsed = parse_cursor_text(raw.decode("utf-8-sig"))
        sid = _fallback_session(path)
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
