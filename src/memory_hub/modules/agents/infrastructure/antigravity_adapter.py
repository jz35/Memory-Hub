"""Read-only Antigravity adapter supporting real transcripts, summaries DB, and legacy fixtures."""

import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import unquote, urlparse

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
from .jsonl_reader import BaseCaptureAdapter, discover_root_sources, scan_bounded_jsonl
from .legacy_compat import legacy_source_key

_TRANSCRIPT_NAMES = ("transcript.jsonl", "transcript_full.jsonl")
_METADATA_NAMES = ("metadata.json", "workspace.json")
_SUMMARY_DB_NAME = "conversation_summaries.db"
_SKIP_SESSION_SEGMENTS = frozenset({".system_generated", "logs"})
_AG_KNOWN_TYPES = frozenset({"USER_INPUT", "PLANNER_RESPONSE", "SYSTEM_MESSAGE", "CHECKPOINT", "GENERIC"})
_WIN_URI_DRIVE_RE = re.compile(r"^/([A-Za-z]:/.*)$")


def _file_uri_to_path(raw: str) -> str:
    """Decode a file:// URI (including percent-encoded Windows drives) to a local path string."""
    text = raw.strip()
    if not text:
        return ""
    if "://" not in text:
        return text
    parsed = urlparse(text)
    if parsed.scheme.lower() != "file":
        return ""
    decoded = unquote(parsed.path or "")
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        decoded = f"//{parsed.netloc}{decoded}"
    match = _WIN_URI_DRIVE_RE.match(decoded)
    if match:
        return match.group(1)
    return decoded


def _extract_workspace_candidates(meta: dict) -> list[str]:
    found: list[str] = []
    for key in ("workspace_paths", "active_workspaces", "workspace_uris"):
        val = meta.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    converted = _file_uri_to_path(item)
                    if converted:
                        found.append(converted)
    single = meta.get("workspace_path")
    if isinstance(single, str) and single.strip():
        converted = _file_uri_to_path(single)
        if converted:
            found.append(converted)
    return sorted(set(found))


def _conversation_id(transcript_path: Path, source_root: Path) -> str:
    cur = transcript_path.parent
    while cur != source_root and cur.is_relative_to(source_root):
        if cur.name not in _SKIP_SESSION_SEGMENTS:
            return cur.name
        cur = cur.parent
    return transcript_path.parent.name


def lookup_antigravity_summary(source_root: Path, conversation_id: str) -> tuple[list[str], str, int | None]:
    """Read workspace paths and parent conversation ID from conversation_summaries.db (read-only)."""
    if not conversation_id:
        return [], "", None
    db_path: Path | None = None
    for candidate in (source_root / _SUMMARY_DB_NAME, source_root.parent / _SUMMARY_DB_NAME):
        try:
            if candidate.is_file() and not candidate.is_symlink():
                db_path = candidate.resolve()
                break
        except OSError:
            continue
    if db_path is None:
        return [], "", None

    try:
        db_mtime = db_path.stat().st_mtime_ns
    except OSError:
        return [], "", None

    uri = f"file:{db_path.as_posix()}?mode=ro"
    direct_parent = ""
    candidates: set[str] = set()
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        try:
            seen: set[str] = set()
            current_id = conversation_id
            for depth in range(6):
                if not current_id or current_id in seen:
                    break
                seen.add(current_id)
                row = conn.execute(
                    "SELECT workspace_uris, parent_conversation_id "
                    "FROM conversation_summaries WHERE conversation_id=?",
                    (current_id,),
                ).fetchone()
                if row is None:
                    break
                ws_raw, parent_id = row[0], row[1] if isinstance(row[1], str) else ""
                if depth == 0:
                    direct_parent = parent_id.strip()
                parsed_uris: list = []
                if isinstance(ws_raw, str) and ws_raw.strip():
                    try:
                        loaded = json.loads(ws_raw)
                        if isinstance(loaded, list):
                            parsed_uris = loaded
                    except ValueError:
                        parsed_uris = []
                for item in parsed_uris:
                    if isinstance(item, str):
                        converted = _file_uri_to_path(item)
                        if converted:
                            candidates.add(converted)
                if candidates:
                    break
                current_id = parent_id.strip()
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return [], "", db_mtime

    return sorted(candidates), direct_parent, db_mtime


def _correlate_workspace(transcript_path: Path, source_root: Path) -> ProjectHint:
    """Walk metadata.json/workspace.json first, then fall back to conversation_summaries.db."""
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

    if not candidates:
        conv_id = _conversation_id(transcript_path, source_root)
        summary_paths, _parent_id, _mtime = lookup_antigravity_summary(source_root, conv_id)
        if summary_paths:
            saw_metadata = True
            candidates.update(summary_paths)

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


def _load_full_content_map(transcript_path: Path, root: Path, wanted_steps: set[int]) -> dict[int, str]:
    """Lazily recover untruncated content strings by step_index from sibling transcript_full.jsonl."""
    if not wanted_steps or transcript_path.name == "transcript_full.jsonl":
        return {}
    full_path = transcript_path.parent / "transcript_full.jsonl"
    try:
        if not full_path.is_file() or full_path.is_symlink() or not full_path.resolve().is_relative_to(root):
            return {}
    except OSError:
        return {}

    recovered: dict[int, str] = {}
    remaining = set(wanted_steps)
    try:
        with full_path.open("rb") as fh:
            for raw in fh:
                if not remaining:
                    break
                if not raw.strip() or not raw.endswith(b"\n"):
                    continue
                try:
                    obj = json.loads(raw.decode("utf-8-sig"))
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                step = obj.get("step_index")
                content = obj.get("content")
                if isinstance(step, int) and step in remaining and isinstance(content, str) and content.strip():
                    recovered[step] = content
                    remaining.discard(step)
    except OSError:
        return recovered
    return recovered


class AntigravityCaptureAdapter(BaseCaptureAdapter):
    """Read-only adapter for real Antigravity transcripts, summaries DB, and legacy fixtures."""

    descriptor = AgentDescriptor(
        agent_id="antigravity",
        display_name="Antigravity",
        experimental=False,
        supported_capabilities=frozenset({"capture", "recall", "handoff"}),
        description="Antigravity transcript capture, MCP recall, lifecycle hooks, and handoffs",
    )
    cursor_version = 1
    compatible_cursor_versions = (1,)
    route_oversized_to_malformed = True

    def discover(self, roots: tuple[str, ...] = ()) -> tuple[AdapterSource, ...]:
        return discover_root_sources(
            "antigravity",
            roots,
            require_dir=True,
            predicate=lambda root: any(
                (p.name in _TRANSCRIPT_NAMES) and p.is_file() and not p.is_symlink()
                for p in root.rglob("*.jsonl")
            ),
        )

    def prepare_session(
        self,
        source: AdapterSource,
        path: Path,
        cp: dict,
        *,
        source_key: str = "",
    ) -> tuple[SessionRef, dict]:
        key = source_key or legacy_source_key("antigravity", path)
        if cp.get("confidence") == "exact" and not cp.get("parser_refresh") and not cp.get("mtime_racy"):
            try:
                st = path.stat()
                if cp.get("size") == st.st_size and cp.get("mtime") == st.st_mtime_ns:
                    return (
                        SessionRef(
                            agent_id="antigravity",
                            source_key=key,
                            path=str(path),
                            native_session_id=str(cp.get("session") or ""),
                            physical_path=str(path),
                            hint=ProjectHint(confidence="exact"),
                        ),
                        {"summary_db_mtime": cp.get("summary_db_mtime")},
                    )
            except OSError:
                pass
        root = Path(source.path).resolve()
        native_sid = _conversation_id(path, root)
        _summary_paths, parent_id, summary_db_mtime = lookup_antigravity_summary(root, native_sid)
        hint = _correlate_workspace(path, root)
        effective_parent = parent_id if (parent_id and hint.confidence == "exact") else ""
        cp_fields = {"confidence": hint.confidence}
        if summary_db_mtime is not None:
            cp_fields["summary_db_mtime"] = summary_db_mtime
        return (
            SessionRef(
                agent_id="antigravity",
                source_key=key,
                path=str(path),
                native_session_id=native_sid,
                parent_session_id=effective_parent,
                kind="subagent" if effective_parent else "main",
                physical_path=str(path),
                hint=hint,
            ),
            {"summary_db_mtime": summary_db_mtime, "checkpoint_fields": cp_fields},
        )

    def fast_unchanged(self, path: Path, stat_result, cp: dict) -> bool:
        if cp.get("confidence") != "exact":
            return False
        return super().fast_unchanged(path, stat_result, cp)

    def can_skip_unchanged(self, source, session, stat, identity, cp, meta) -> bool:
        return (
            not cp.get("parser_refresh")
            and not cp.get("mtime_racy")
            and cp.get("size") == stat.st_size
            and cp.get("mtime") == stat.st_mtime_ns
            and (
                cp.get("confidence") == "exact"
                or cp.get("summary_db_mtime") == meta.get("summary_db_mtime")
            )
        )

    def malformed_warning_message(self, code: str = "invalid_transcript") -> str:
        if code == "oversized_record":
            return "已跳过超长 Antigravity 日志记录。"
        return "已跳过无法解析或未知格式的 Antigravity 日志记录。"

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

        pending_events: list[tuple[int, str, str, str | None, str, int | None, bool]] = []
        wanted_full_steps: set[int] = set()
        records, diagnostics, end, prefix_hash_hex, hit_eof = scan_bounded_jsonl(
            path,
            offset=offset,
            record_limit=self.record_limit,
            max_bytes=max_bytes,
            drain_oversized=True,
        )
        for start, raw in records:
            try:
                obj = json.loads(raw.decode("utf-8-sig"))
            except ValueError as exc:
                diagnostics.append({"code": "invalid_json", "offset": start, "detail": str(exc)})
                continue
            if not isinstance(obj, dict):
                diagnostics.append({"code": "unknown_format", "offset": start, "keys": []})
                continue

            rec_type = obj.get("type")
            if isinstance(rec_type, str) and rec_type in _AG_KNOWN_TYPES:
                src = obj.get("source")
                content = obj.get("content")
                step_idx = obj.get("step_index") if isinstance(obj.get("step_index"), int) else None
                truncated = "content" in (obj.get("truncated_fields") or ())
                if rec_type == "USER_INPUT":
                    if src in (None, "", "USER_EXPLICIT") and isinstance(content, str) and content.strip():
                        ts = obj.get("created_at") if isinstance(obj.get("created_at"), str) else None
                        nid = f"{session.native_session_id}:step-{step_idx}" if step_idx is not None else ""
                        if truncated and step_idx is not None:
                            wanted_full_steps.add(step_idx)
                        pending_events.append((start, "user", content, ts, nid, step_idx, truncated))
                elif rec_type == "PLANNER_RESPONSE":
                    if src in (None, "", "MODEL") and isinstance(content, str) and content.strip():
                        ts = obj.get("created_at") if isinstance(obj.get("created_at"), str) else None
                        nid = f"{session.native_session_id}:step-{step_idx}" if step_idx is not None else ""
                        if truncated and step_idx is not None:
                            wanted_full_steps.add(step_idx)
                        pending_events.append((start, "assistant", content, ts, nid, step_idx, truncated))
                # SYSTEM_MESSAGE, CHECKPOINT, GENERIC, and tool-only PLANNER_RESPONSE are skipped silently.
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
            pending_events.append((start, role, body, ts, native_id, None, False))

        full_map = _load_full_content_map(path, root, wanted_full_steps) if wanted_full_steps else {}
        events: list[CapturedEvent] = []
        cwd_val = session.hint.cwd if session.hint.confidence == "exact" else ""
        for start, role, body, ts, native_id, step_idx, truncated in pending_events:
            final_body = full_map.get(step_idx, body) if (truncated and step_idx is not None) else body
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
                    content=final_body,
                    timestamp=ts,
                    cwd=cwd_val,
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
            prefix_hash=prefix_hash_hex,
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
            include_globs=("transcript*.jsonl", "metadata.json", "workspace.json", "conversation_summaries.db"),
            exclude_if_sibling=(("transcript_full.jsonl", "transcript.jsonl"),),
        )
