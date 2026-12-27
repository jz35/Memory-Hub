"""Experimental read-only Antigravity adapter testing multi-file workspace correlation."""

import hashlib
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
    WatchSpec,
    stable_event_id,
)
from .legacy_compat import legacy_source_key

_TRANSCRIPT_NAMES = ("transcript.jsonl", "transcript_full.jsonl")
_METADATA_NAMES = ("metadata.json", "workspace.json")
_SKIP_SESSION_SEGMENTS = frozenset({".system_generated", "logs"})


def _extract_workspace_candidates(meta: dict) -> list[str]:
    found: list[str] = []
    for key in ("workspace_paths", "active_workspaces"):
        val = meta.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    found.append(item.strip())
    single = meta.get("workspace_path")
    if isinstance(single, str) and single.strip():
        found.append(single.strip())
    return sorted(set(found))


def _conversation_id(transcript_path: Path, source_root: Path) -> str:
    cur = transcript_path.parent
    while cur != source_root and cur.is_relative_to(source_root):
        if cur.name not in _SKIP_SESSION_SEGMENTS:
            return cur.name
        cur = cur.parent
    return transcript_path.parent.name


def _correlate_workspace(transcript_path: Path, source_root: Path) -> ProjectHint:
    """Walk up to source_root checking metadata.json/workspace.json without guessing."""
    search_dirs: list[Path] = []
    cur = transcript_path.parent
    while cur.is_relative_to(source_root) and len(search_dirs) < 8:
        search_dirs.append(cur)
        if cur == source_root:
            break
        cur = cur.parent

    candidates: set[str] = set()
    saw_metadata = False
    for directory in search_dirs:
        if directory.is_symlink():
            continue
        found_in_dir = False
        for meta_name in _METADATA_NAMES:
            meta_file = directory / meta_name
            if not meta_file.is_file() or meta_file.is_symlink():
                continue
            saw_metadata = True
            found_in_dir = True
            try:
                raw = json.loads(meta_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return ProjectHint(confidence="missing", diagnostic="invalid_workspace_metadata")
            if isinstance(raw, dict):
                candidates.update(_extract_workspace_candidates(raw))
        if found_in_dir and candidates:
            break

    if len(candidates) == 1:
        ws = next(iter(candidates))
        return ProjectHint(cwd=ws, workspace_path=ws, candidate_paths=(ws,), confidence="exact")
    if len(candidates) > 1:
        return ProjectHint(
            candidate_paths=tuple(sorted(candidates)),
            confidence="ambiguous",
            diagnostic="multiple_candidate_workspaces",
        )
    return ProjectHint(
        confidence="missing",
        diagnostic="missing_workspace_metadata" if not saw_metadata else "empty_workspace_metadata",
    )


class AntigravityCaptureAdapter:
    """Experimental read-only adapter for Antigravity multi-file transcript/metadata layouts.

    Remains marked experimental until validated with authorized real-platform captures.
    """

    descriptor = AgentDescriptor(
        agent_id="antigravity",
        display_name="Antigravity",
        experimental=True,
        supported_capabilities=frozenset({"capture"}),
        description="Experimental multi-file transcript and workspace correlation probe",
    )
    cursor_version = 1
    compatible_cursor_versions = (1,)

    def discover(self, roots: tuple[str, ...] = ()) -> tuple[AdapterSource, ...]:
        discovered: list[AdapterSource] = []
        for raw in roots:
            root = Path(raw)
            if not root.is_dir() or root.is_symlink():
                continue
            if any(
                (p.name in _TRANSCRIPT_NAMES) and p.is_file() and not p.is_symlink()
                for p in root.rglob("*.jsonl")
            ):
                discovered.append(
                    AdapterSource(
                        agent_id="antigravity",
                        path=str(root.resolve()),
                        source_id=legacy_source_key("antigravity", root),
                    )
                )
        return tuple(discovered)

    def enumerate(self, source: AdapterSource) -> tuple[SessionRef, ...]:
        root = Path(source.path).resolve()
        if not root.is_dir() or root.is_symlink():
            return ()
        selected: dict[Path, Path] = {}
        for path in sorted(root.rglob("*.jsonl")):
            if path.is_symlink() or not path.is_file() or path.name not in _TRANSCRIPT_NAMES:
                continue
            if not path.resolve().is_relative_to(root):
                continue
            prev = selected.get(path.parent)
            if prev is None or (path.name == "transcript.jsonl" and prev.name != "transcript.jsonl"):
                selected[path.parent] = path
        sessions: list[SessionRef] = []
        for path in (selected[d] for d in sorted(selected)):
            hint = _correlate_workspace(path, root)
            sessions.append(
                SessionRef(
                    agent_id="antigravity",
                    source_key=legacy_source_key("antigravity", path),
                    path=str(path),
                    native_session_id=_conversation_id(path, root),
                    physical_path=str(path),
                    hint=hint,
                )
            )
        return tuple(sessions)

    def resolve(self, source: AdapterSource, session: SessionRef) -> ProjectHint:
        return _correlate_workspace(Path(session.path), Path(source.path).resolve())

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
            raise ValueError("antigravity transcript escaped its root")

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
                raw = fh.readline(4 * 1024 * 1024 + 1)
                if not raw:
                    hit_eof = True
                    break
                if not raw.endswith(b"\n"):
                    break
                consumed.update(raw)
                end = fh.tell()
                if not raw.strip():
                    continue
                try:
                    obj = json.loads(raw.decode("utf-8-sig"))
                except ValueError as exc:
                    diagnostics.append({"code": "invalid_json", "offset": start, "detail": str(exc)})
                    continue
                if not isinstance(obj, dict):
                    diagnostics.append({"code": "unknown_format", "offset": start, "keys": []})
                    continue
                role = obj.get("role")
                body = obj.get("text") if isinstance(obj.get("text"), str) else obj.get("content")
                if role not in ("user", "assistant") or not isinstance(body, str) or not body.strip():
                    diagnostics.append(
                        {"code": "unknown_format", "offset": start, "keys": sorted(obj.keys())}
                    )
                    continue
                native_id = obj.get("id") if isinstance(obj.get("id"), str) else ""
                ts = obj.get("timestamp") if isinstance(obj.get("timestamp"), str) else None
                events.append(
                    CapturedEvent(
                        agent_id="antigravity",
                        source_key=session.source_key,
                        native_session_id=session.native_session_id,
                        event_id=stable_event_id(
                            session.source_key, generation, start, 0, native_id=native_id
                        ),
                        source_order=start,
                        role=role,
                        kind="message",
                        content=body,
                        timestamp=ts,
                        cwd=session.hint.cwd if session.hint.confidence == "exact" else "",
                        native_event_id=native_id,
                        source_ref={"path": session.path, "offset": start},
                    )
                )

        finished = hit_eof or end == stat.st_size
        candidate = Checkpoint(
            source_key=session.source_key,
            adapter_id="antigravity",
            cursor_version=self.cursor_version,
            offset=end,
            generation=generation,
            prefix_hash=consumed.hexdigest(),
            identity=identity,
            cursor={"finished": finished, "confidence": session.hint.confidence},
        )
        return ReadBatch(
            events=tuple(events),
            candidate_checkpoint=candidate,
            has_more=(not finished) and (end - offset >= max_bytes),
            diagnostics=tuple(diagnostics),
        )

    def watch_spec(self, source: AdapterSource) -> WatchSpec:
        return WatchSpec(
            agent_id="antigravity",
            root=str(Path(source.path).resolve()),
            include_globs=("transcript*.jsonl", "metadata.json", "workspace.json"),
        )
