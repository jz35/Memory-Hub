"""Shared bounded JSONL reader with oversized recovery, zstd metadata, and parser refresh."""

from collections.abc import Callable
import hashlib
import os
from pathlib import Path

from ....ingestion.codex_archive import UNCOMPRESSED_LINE_CEILING, archived_codex, open_transcript, prefix_digest
from ....ingestion.oversized_records import absolute_cwd, read_oversized_line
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


def discover_root_sources(
    agent_id: str,
    roots: tuple[str, ...],
    *,
    require_dir: bool = False,
    predicate: Callable[[Path], bool] | None = None,
    options_fn: Callable[[Path], dict] | None = None,
) -> tuple[AdapterSource, ...]:
    """Build AdapterSource entries for existing non-symlink roots."""
    out: list[AdapterSource] = []
    for raw in roots:
        path = Path(raw)
        exists = path.is_dir() if require_dir else path.exists()
        if not exists or path.is_symlink():
            continue
        if predicate is not None and not predicate(path):
            continue
        out.append(
            AdapterSource(
                agent_id=agent_id,
                path=str(path.resolve()),
                source_id=legacy_source_key(agent_id, path),
                options=options_fn(path) if options_fn is not None else {},
            )
        )
    return tuple(out)


def scan_bounded_jsonl(
    path: Path,
    *,
    offset: int,
    record_limit: int,
    max_bytes: int,
    drain_oversized: bool = False,
) -> tuple[list[tuple[int, bytes]], list[dict], int, str, bool]:
    """Read complete bounded JSONL lines from offset while tracking sha256 prefix hash."""
    records: list[tuple[int, bytes]] = []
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
            raw = fh.readline(record_limit + 1)
            if not raw:
                hit_eof = True
                break
            if len(raw) > record_limit:
                if not drain_oversized:
                    diagnostics.append({"code": "oversized_record", "offset": start})
                    break
                consumed.update(raw)
                saw_newline = raw.endswith(b"\n")
                while not saw_newline:
                    extra = fh.readline(65536)
                    if not extra:
                        hit_eof = True
                        break
                    consumed.update(extra)
                    if extra.endswith(b"\n"):
                        saw_newline = True
                if not saw_newline:
                    break
                end = fh.tell()
                diagnostics.append({
                    "code": "oversized_record",
                    "offset": start,
                    "bytes": end - start,
                    "context": {"session_known": False, "cwd_known": False},
                })
                continue
            if not raw.endswith(b"\n"):
                break
            consumed.update(raw)
            end = fh.tell()
            if not raw.strip():
                continue
            records.append((start, raw))
    return records, diagnostics, end, consumed.hexdigest(), hit_eof


def iter_safe_jsonl_files(root: Path, *, max_files: int | None = None) -> list[Path]:
    """Walk root without following symlinks or junctions, returning sorted .jsonl files inside root."""
    if not root.is_dir() or root.is_symlink():
        return []
    found: list[Path] = []
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                path = Path(entry.path)
                is_junction = getattr(entry, "is_junction", None)
                try:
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
                        found.append(path)
                        if max_files is not None and len(found) > max_files:
                            raise ValueError(f"source exceeds max_files limit ({max_files})")
                except OSError:
                    continue
    return found


class BaseCaptureAdapter:
    """Shared default lifecycle hooks for CaptureAdapter implementations."""

    descriptor: AgentDescriptor
    cursor_version: int = 1
    compatible_cursor_versions: tuple[int, ...] = (1,)
    quarantine_on_rewrite: bool = False
    tracks_malformed_counts: bool = False
    route_oversized_to_malformed: bool = False
    requires_cwd_for_shared_root: bool = True
    allow_malformed_skip: bool = False
    watch_include_globs: tuple[str, ...] = ("*.jsonl",)
    watch_ignore_dirs: tuple[str, ...] = ()
    watch_supports_archives: bool = False
    watch_exclude_if_sibling: tuple[tuple[str, str], ...] = ()

    def __init__(self, record_limit: int = DEFAULT_RECORD_LIMIT) -> None:
        self.record_limit = record_limit

    def discover(self, roots: tuple[str, ...] = ()) -> tuple[AdapterSource, ...]:
        return discover_root_sources(self.descriptor.agent_id, roots)

    def is_snapshot_path(self, path: Path) -> bool:
        return False

    def physical_path(self, path: Path) -> tuple[Path, bool]:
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
        key = source_key or legacy_source_key(source.agent_id, path)
        sid = str(cp.get("session") or "") if cp else ""
        ref = SessionRef(
            agent_id=source.agent_id,
            source_key=key,
            path=str(path),
            native_session_id=sid,
            compressed=compressed,
            physical_path=str(physical),
        )
        hint = self.resolve(source, ref)
        return (
            SessionRef(
                agent_id=ref.agent_id,
                source_key=key,
                path=ref.path,
                native_session_id=sid,
                compressed=compressed,
                physical_path=str(physical),
                hint=hint,
            ),
            {},
        )

    def fast_unchanged(self, path: Path, stat_result, cp: dict) -> bool:
        """Fast stat-only unchanged check using scandir WIN32_FIND_DATA / POSIX stat (never used for identity)."""
        return (
            bool(cp)
            and not cp.get("quarantined")
            and not cp.get("parser_refresh")
            and not cp.get("mtime_racy")
            and cp.get("parser_version", 1) >= self.cursor_version
            and cp.get("size") == stat_result.st_size
            and cp.get("mtime") == stat_result.st_mtime_ns
        )

    def can_skip_unchanged(
        self,
        source: AdapterSource,
        session: SessionRef,
        stat,
        identity: str,
        cp: dict,
        meta: dict,
    ) -> bool:
        return (
            not session.compressed
            and not cp.get("parser_refresh")
            and not cp.get("mtime_racy")
            and cp.get("size") == stat.st_size
            and cp.get("mtime") == stat.st_mtime_ns
        )

    def malformed_warning_message(self, code: str = "invalid_transcript") -> str:
        return "已跳过无法解析的日志记录。"

    def caught_up_detail(self, path: Path) -> str:
        return ""

    def resolve(self, source: AdapterSource, session: SessionRef) -> ProjectHint:
        return session.hint

    def watch_spec(self, source: AdapterSource) -> WatchSpec:
        return WatchSpec(
            agent_id=self.descriptor.agent_id,
            root=str(Path(source.path).resolve()),
            include_globs=self.watch_include_globs,
            ignore_dirs=self.watch_ignore_dirs,
            supports_archives=self.watch_supports_archives,
            exclude_if_sibling=self.watch_exclude_if_sibling,
        )

    def _parse_jsonl_line(self, raw: bytes) -> list:
        agent_id = getattr(getattr(self, "descriptor", None), "agent_id", type(self).__name__)
        raise TypeError(f"{agent_id} must implement _parse_jsonl_line or override read()")

    def _jsonl_opener_factory(self, source: AdapterSource) -> Callable[[Path, bool], Callable] | None:
        return None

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
            parse_line=self._parse_jsonl_line,
            allow_malformed_skip=self.allow_malformed_skip,
            opener_factory=self._jsonl_opener_factory(source),
            stop=stop,
            prefix_hash_fn=prefix_hash_fn,
        )

    def _scan_simple_jsonl(
        self,
        source: AdapterSource,
        session: SessionRef,
        checkpoint: Checkpoint | None,
        *,
        max_bytes: int,
        drain_oversized: bool,
        escape_error: str,
    ):
        path = Path(session.path)
        root = Path(source.path).resolve()
        if path.is_symlink() or not path.resolve().is_relative_to(root) or not path.is_file():
            raise ValueError(escape_error)
        stat = path.stat()
        identity = f"{stat.st_dev}:{stat.st_ino}"
        offset = checkpoint.offset if (checkpoint is not None and checkpoint.identity == identity) else 0
        generation = checkpoint.generation if checkpoint is not None else 0
        if stat.st_size < offset:
            offset = 0
            generation += 1
        records, diagnostics, end, prefix_hash_hex, hit_eof = scan_bounded_jsonl(
            path,
            offset=offset,
            record_limit=self.record_limit,
            max_bytes=max_bytes,
            drain_oversized=drain_oversized,
        )
        return path, root, stat, identity, offset, generation, records, diagnostics, end, prefix_hash_hex, hit_eof

    def _read_jsonl_batch(
        self,
        source: AdapterSource,
        session: SessionRef,
        checkpoint: Checkpoint | None,
        *,
        max_bytes: int,
        parse_line: Callable[[bytes], list],
        allow_malformed_skip: bool,
        opener_factory: Callable[[Path, bool], Callable] | None = None,
        stop=None,
        prefix_hash_fn=None,
    ) -> ReadBatch:
        return read_jsonl_batch(
            agent_id=self.descriptor.agent_id,
            cursor_version=self.cursor_version,
            compatible_cursor_versions=self.compatible_cursor_versions,
            record_limit=self.record_limit,
            source=source,
            session=session,
            checkpoint=checkpoint,
            max_bytes=max_bytes,
            parse_line=parse_line,
            allow_malformed_skip=allow_malformed_skip,
            opener_factory=opener_factory,
            stop=stop,
            prefix_hash_fn=prefix_hash_fn,
        )


def fallback_session(path: Path) -> str:
    return f"{path.stem}:{hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:12]}"


def prefix_hash(opener: Callable, count: int, stop=None) -> str:
    digest = hashlib.sha256()
    with opener() as fh:
        remaining = count
        while remaining:
            if stop is not None and stop.is_set():
                raise InterruptedError("collection stopped")
            chunk = fh.read(min(65536, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def check_boundary(source: AdapterSource, path: Path) -> None:
    if source.authorized_root:
        allowed = Path(source.authorized_root)
        st = allowed.stat()
        if (
            f"{st.st_dev}:{st.st_ino}" != source.root_identity
            or not path.resolve().is_relative_to(allowed)
            or path.is_symlink()
        ):
            raise ValueError("source left its authorized root")


def read_jsonl_batch(
    *,
    agent_id: str,
    cursor_version: int,
    compatible_cursor_versions: tuple[int, ...],
    record_limit: int,
    source: AdapterSource,
    session: SessionRef,
    checkpoint: Checkpoint | None,
    max_bytes: int,
    parse_line: Callable[[bytes], list],
    allow_malformed_skip: bool,
    opener_factory: Callable[[Path, bool], Callable] | None = None,
    stop=None,
    prefix_hash_fn=None,
) -> ReadBatch:
    """Read up to max_bytes of complete JSONL records without advancing past partial lines."""
    path = Path(session.path)
    check_boundary(source, path)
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
        check_boundary(source, physical)

    hash_prefix = prefix_hash_fn if prefix_hash_fn is not None else prefix_hash
    if opener_factory is not None:
        _open = opener_factory(path, compressed)
    else:
        def _open():
            return open_transcript(path) if compressed else path.open("rb")

    def _call_prefix_hash(count: int) -> str:
        if prefix_hash_fn is not None:
            if compressed or opener_factory is not None:
                return hash_prefix(path, count, stop, opener=_open)
            return hash_prefix(path, count, stop)
        return prefix_hash(_open, count, stop)

    stat = physical.stat()
    identity = f"{stat.st_dev}:{stat.st_ino}"

    compatible, _ = check_cursor_compatibility(checkpoint, cursor_version, compatible_cursor_versions)
    cp = checkpoint if (checkpoint is not None and compatible) else None
    parser_changed = bool(cp is not None and agent_id == "cursor" and cp.cursor_version < cursor_version)
    refreshing = parser_changed or bool(cp is not None and cp.cursor.get("parser_refresh"))
    offset = cp.offset if cp is not None else 0
    generation = cp.generation if cp is not None else 0
    prev_cursor = dict(cp.cursor) if cp is not None else {}

    if offset:
        if compressed:
            same_container = (
                prev_cursor.get("storage") == "zstd"
                and prev_cursor.get("container_size") == stat.st_size
                and prev_cursor.get("container_mtime") == stat.st_mtime_ns
                and prev_cursor.get("container_identity") == identity
            )
            if same_container:
                rewritten = False
            else:
                digest, complete = prefix_digest(_open, offset, stop)
                rewritten = (not complete) or digest != (cp.prefix_hash if cp else "")
        else:
            rewritten = (
                stat.st_size < offset
                or (cp is not None and cp.identity != identity)
                or _call_prefix_hash(offset) != (cp.prefix_hash if cp else "")
            )
    else:
        rewritten = False

    if rewritten:
        offset = 0
        generation += 1
        prev_cursor = {}
    elif parser_changed:
        offset = 0  # Parser-only replays keep generation and byte-offset identities intact.

    context = {
        "session": str(prev_cursor.get("session") or fallback_session(path)) if offset else fallback_session(path),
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
        check_boundary(source, path)
        remaining = offset
        while remaining:
            if stop is not None and stop.is_set():
                raise InterruptedError("collection stopped")
            chunk = fh.read(min(65536, remaining))
            if not chunk:
                raise ValueError("source shortened during read; retry next scan")
            consumed.update(chunk)
            remaining -= len(chunk)
        if offset and cp is not None and consumed.hexdigest() != cp.prefix_hash:
            raise ValueError("consumed prefix changed during read; retry source validation")

        while end - offset < max_bytes:
            if stop is not None and stop.is_set():
                raise InterruptedError("collection stopped")
            start = fh.tell()
            raw = fh.readline(record_limit + 1)
            if not raw:
                hit_eof = True
                break
            if len(raw) > record_limit:
                limit = fh.tell() + UNCOMPRESSED_LINE_CEILING if compressed else stat.st_size
                recovered = read_oversized_line(agent_id, fh, raw, consumed, limit)
                if recovered is None:
                    break
                consumed, fields = recovered
                end = fh.tell()
                if fields is None:
                    context["session_known"] = context["cwd_known"] = False
                else:
                    for field_name, value in fields.items():
                        context[field_name] = value
                        context[field_name + "_known"] = True
                diagnostics.append({"code": "oversized_record", "offset": start, "context": dict(context)})
                continue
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
                    diagnostics.append({"code": "invalid_transcript", "offset": start, "detail": str(exc)})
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
                            session.source_key, generation, start, line_idx, native_id=ev.native_id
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
    if end > offset and _call_prefix_hash(end) != read_hash:
        raise ValueError("source changed during read; retry next scan")
    more = (not finished) and (end - offset >= max_bytes)
    new_cursor = {
        **context,
        "finished": finished,
        "rewritten": rewritten,
        "parser_changed": parser_changed,
        "parser_refresh": bool(refreshing and not finished),
    }
    if compressed:
        new_cursor.update(
            storage="zstd",
            container_size=stat.st_size,
            container_mtime=stat.st_mtime_ns,
            container_identity=identity,
            archive_complete=finished,
        )
    candidate = Checkpoint(
        source_key=session.source_key,
        adapter_id=agent_id,
        cursor_version=cursor_version,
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
