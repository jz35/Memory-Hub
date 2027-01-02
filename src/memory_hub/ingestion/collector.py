"""File notifications are hints. Transactional checkpoints and rescans provide recovery."""

import asyncio
from contextlib import suppress
import hashlib
import json
from pathlib import Path
import sys

from watchfiles import awatch

from ..models import Event
from ..modules.agents.public import (
    AdapterSource,
    AgentRegistry,
    SessionRef,
    build_default_agent_registry,
    checkpoint_from_legacy_dict,
    checkpoint_to_legacy_dict,
    lookup_antigravity_summary,
)
from .adapters import CURSOR_PARSER_VERSION, parse_claude_record, parse_cursor_text, parse_custom_record, parse_record
from .codex_archive import (
    UNCOMPRESSED_LINE_CEILING,
    archived_codex,
    logical_jsonl,
    open_transcript,
    prefix_digest,
)
from .custom_sources import open_custom_log
from .oversized_records import absolute_cwd, read_oversized_line
from .targeted_scheduler import TargetedScheduler
from .task_sessions import route, link_source_event

MACOS_RESCAN_SECONDS = 10


def prefix_hash(path, count, stop=None, *, opener=None):
    digest = hashlib.sha256()
    with (opener() if opener else Path(path).open("rb")) as f:
        remaining = count
        while remaining:
            if stop and stop.is_set():
                raise InterruptedError("collection stopped")
            piece = f.read(min(65536, remaining))
            if not piece:
                break
            digest.update(piece)
            remaining -= len(piece)
    return digest.hexdigest()


class Collector:
    def __init__(
        self,
        store,
        sources,
        record_limit=4 * 1024 * 1024,
        discovery=None,
        scout=None,
        *,
        targeted_scheduling: bool = True,
        scheduler: TargetedScheduler | None = None,
        registry: AgentRegistry | None = None,
        use_adapter_registry: bool = True,
    ):
        self.store, self.sources, self.record_limit = store, sources, record_limit
        self.discovery, self.scout = discovery, scout
        self.targeted_scheduling = targeted_scheduling
        self.scheduler = scheduler or TargetedScheduler()
        self.use_adapter_registry = use_adapter_registry
        self.registry = registry if registry is not None else build_default_agent_registry(store=store)
        self.stop = asyncio.Event()
        self._scan_lock = asyncio.Lock()
        self.scan_requested = asyncio.Event()
        self._targeted_ready = asyncio.Event()
        self._root_resolve_cache: dict[str, Path] = {}
        self._watcher_backoff_base = 0.5
        self._watcher_backoff_max = 30.0

    def _capture_adapter_for(self, source):
        if self.registry is None:
            return None
        if not self.use_adapter_registry and source.tool != "antigravity":
            return None
        return self.registry.resolve_capture_for_source(source.tool, source.custom_spec)

    @staticmethod
    def _adapter_source(source, root: Path) -> AdapterSource:
        filt = (source.project_filter,) if isinstance(source.project_filter, str) else source.project_filter
        return AdapterSource(
            agent_id=source.tool,
            path=str(root),
            source_id=f"{source.tool}:{root}",
            project_id=source.project_id,
            enabled=source.enabled,
            project_filter=filt,
            authorized_root=source.authorized_root,
            root_identity=source.root_identity,
            options={"custom_spec": dict(source.custom_spec)} if source.custom_spec else {},
        )

    def _resolve_root(self, raw: str | Path) -> Path:
        key = str(raw)
        cached = self._root_resolve_cache.get(key)
        if cached is not None:
            return cached
        resolved = Path(raw).resolve()
        self._root_resolve_cache[key] = resolved
        return resolved

    def _active_sources(self, snapshot=None):
        sources = list(self.sources)
        seen = {(s.tool, str(self._resolve_root(s.path))) for s in sources}
        if self.discovery:
            for discovered in self.discovery.sources(snapshot):
                key = (discovered.tool, str(self._resolve_root(discovered.path)))
                if key not in seen:
                    sources.append(discovered)
                    seen.add(key)
        return [s for s in sources if s.enabled]

    def _match_sources_for_path(self, candidate: Path, sources, root_cache=None):
        matched = []
        for source in sources:
            try:
                if root_cache is not None:
                    root = root_cache.get(source.path)
                    if root is None:
                        root = self._resolve_root(source.path)
                        root_cache[source.path] = root
                else:
                    root = self._resolve_root(source.path)
            except OSError:
                continue
            if candidate == root:
                matched.append((source, root))
                continue
            if source.tool == "codex" and candidate.name.endswith(".jsonl.zst"):
                if logical_jsonl(candidate) == root:
                    matched.append((source, root))
                    continue
            if root.is_dir():
                try:
                    if candidate.is_relative_to(root):
                        matched.append((source, root))
                except ValueError:
                    continue
        return matched

    def enqueue_changed_paths(self, paths, *, priority: str = "live") -> int:
        """Route watcher paths directly into the bounded TargetedScheduler without directory scans."""
        sources = self._active_sources()
        root_cache = {}
        enqueued = 0
        for raw in paths:
            raw_path = Path(raw)
            if not (raw_path.name.endswith(".jsonl.zst") or raw_path.suffix in (".jsonl", ".txt")):
                continue
            try:
                if raw_path.is_symlink():
                    continue
                resolved = raw_path.resolve()
                est_bytes = resolved.stat().st_size if resolved.is_file() else 0
            except OSError:
                continue
            matches = self._match_sources_for_path(resolved, sources, root_cache)
            for source, root in matches:
                adapter = self._capture_adapter_for(source)
                if adapter is not None:
                    spec = adapter.watch_spec(self._adapter_source(source, root))
                    if not spec.matches_path(resolved):
                        continue
                elif source.tool == "antigravity":
                    if resolved.name not in ("transcript.jsonl", "transcript_full.jsonl"):
                        continue
                    if resolved.name == "transcript_full.jsonl" and (resolved.parent / "transcript.jsonl").is_file():
                        continue
                logical = (
                    logical_jsonl(resolved)
                    if (source.tool == "codex" and resolved.name.endswith(".jsonl.zst"))
                    else resolved
                )
                try:
                    self.check_boundary(source, resolved)
                except (ValueError, OSError):
                    self._diagnostic(
                        source, resolved, "error", "来源已离开授权目录或授权目录发生变化。",
                        key=self.key(source, root) if source.authorized_root else "configured:" + self.key(source, root),
                        code="source_boundary",
                    )
                    continue
                src_key = f"{source.tool}:{root}"
                if self.scheduler.enqueue(
                    str(logical),
                    src_key,
                    str(root),
                    priority=priority,
                    est_bytes=est_bytes,
                ):
                    enqueued += 1
        if enqueued or self.scheduler.has_pending():
            self._targeted_ready.set()
        return enqueued

    def sync_targeted(self, max_files: int = 64) -> dict:
        """Sync only scheduled changed files without enumerating source directories."""
        if self.stop.is_set():
            return {"processed": 0, "requeued": 0, "recovered": False, "more": False}
        processed = 0
        requeued = 0
        sources = self._active_sources()
        root_cache = {}
        batch = self.scheduler.pop_batch(max_items=max_files)
        for item in batch:
            if self.stop.is_set():
                self.scheduler.complete(item.path)
                break
            needs_more = False
            try:
                path = Path(item.path)
                matches = [
                    (src, root)
                    for src, root in self._match_sources_for_path(path, sources, root_cache)
                    if f"{src.tool}:{root}" == item.source_key
                ]
                if not matches:
                    self.scheduler.drop_source(item.source_key)
                for source, root in matches:
                    root_key = (
                        self.key(source, root)
                        if source.authorized_root
                        else "configured:" + self.key(source, root)
                    )
                    try:
                        physical, _ = self._physical_log(source, path)
                        self.check_boundary(source, physical if physical.exists() else path)
                        needs_more = bool(self._sync(source, path)) or needs_more
                        processed += 1
                    except FileNotFoundError:
                        self._diagnostic(source, path, "unavailable", "日志文件暂不可用。", code="file_missing")
                    except (ValueError, OSError) as exc:
                        self._diagnostic(source, path, "error", f"{type(exc).__name__}: {exc}", key=root_key)
                    except Exception as exc:
                        if self.stop.is_set() and isinstance(exc, InterruptedError):
                            return {"processed": processed, "requeued": requeued, "recovered": False, "more": False}
                        self._diagnostic(source, path, "error", f"{type(exc).__name__}: {exc}")
            finally:
                was_requeued = self.scheduler.complete(item.path)
                if needs_more and not was_requeued:
                    root_hint = str(Path(item.path).parent)
                    self.scheduler.enqueue(item.path, item.source_key, root_hint, priority="backfill")
                    was_requeued = True
                if was_requeued:
                    requeued += 1

        overflow_roots = self.scheduler.consume_rescan_roots()
        recovered = False
        if overflow_roots and not self.stop.is_set():
            recovered = True
            self.scan_once()
        return {
            "processed": processed,
            "requeued": requeued,
            "recovered": recovered,
            "more": self.scheduler.has_pending(),
        }

    def scan_once(self):
        more = False
        if self.stop.is_set():
            return False
        self._root_resolve_cache.clear()
        snapshot = None
        if self.scout:
            try:
                snapshot = self.scout.scan()
            except (OSError, ValueError) as exc:
                self.store.diagnostic("auto-projects", "error", f"{type(exc).__name__}: {exc}")
        sources = list(self.sources)
        seen = {(s.tool, str(self._resolve_root(s.path))) for s in sources}
        if self.discovery:
            for discovered in self.discovery.sources(snapshot):
                if (discovered.tool, str(self._resolve_root(discovered.path))) not in seen:
                    sources.append(discovered)
                    seen.add((discovered.tool, str(self._resolve_root(discovered.path))))
        with self.store.lock:
            cp_cache = {
                row[0]: json.loads(row[1])
                for row in self.store.db.execute("SELECT source_id, state FROM checkpoints")
            }
        for source in sources:
            if self.stop.is_set():
                return False
            if not source.enabled:
                continue
            root = self._resolve_root(source.path)
            root_key = self.key(source, root) if source.authorized_root else "configured:" + self.key(source, root)
            archive = archived_codex(root) if source.tool == "codex" else None
            if not root.exists() and archive is None:
                file_missing = bool(source.authorized_root) or root.suffix in (".jsonl", ".txt")
                self._diagnostic(source, root, "unavailable", "日志文件暂不可用。" if file_missing else "来源路径暂不可用。",
                                 key=root_key, code="file_missing" if file_missing else "source_missing")
                continue
            try:
                boundary = archive if archive is not None and not root.exists() else Path(source.path)
                self.check_boundary(source, boundary)
            except (ValueError, OSError):
                self._diagnostic(source, root, "error", "来源已离开授权目录或授权目录发生变化。",
                                 key=root_key, code="source_boundary")
                continue
            if not source.authorized_root:
                self.store.ingest.clear_diagnostic(root_key)
                self.store.ingest.clear_diagnostic(str(root), detail="source does not exist")
            count = 0
            for path in self._iter_logs(source, root, archive):
                if self.stop.is_set():
                    return False
                count += 1
                if count > 10000:
                    self._diagnostic(source, root, "error", "来源超过 10000 个文件，请缩小扫描范围。", key=root_key)
                    break
                try:
                    more = bool(self._sync(source, path, cp_cache=cp_cache)) or more
                except FileNotFoundError:
                    self._diagnostic(source, path, "unavailable", "日志文件暂不可用。", code="file_missing")
                except Exception as exc:
                    if self.stop.is_set() and isinstance(exc, InterruptedError):
                        return False
                    self._diagnostic(source, path, "error", f"{type(exc).__name__}: {exc}")
        return more

    def _iter_logs(self, source, root, archive):
        if root.is_file() or archive is not None:
            yield root
            return
        if not root.is_dir():
            return
        adapter = self._capture_adapter_for(source)
        if adapter is not None:
            spec = adapter.watch_spec(self._adapter_source(source, root))
            ignore_dirs = set(spec.ignore_dirs)
            for path in root.rglob("*"):
                if self.stop.is_set():
                    return
                if path.is_symlink():
                    continue
                if ignore_dirs and any(part in ignore_dirs for part in path.relative_to(root).parts[:-1]):
                    continue
                if spec.supports_archives and path.name.endswith(".jsonl.zst"):
                    logical = logical_jsonl(path)
                    try:
                        if logical.is_file() or not path.resolve().is_relative_to(root):
                            continue
                    except OSError:
                        continue
                    yield logical
                    continue
                if not path.is_file() or not spec.matches_path(path):
                    continue
                if path.suffix not in (".jsonl", ".txt"):
                    continue
                yield path
            return
        if source.tool == "antigravity":
            self._diagnostic(
                source, root, "error",
                "Antigravity 采集需要统一适配器注册表。",
                code="adapter_unavailable",
            )
            return
        for path in root.rglob("*"):
            if self.stop.is_set():
                return
            if path.is_symlink():
                continue
            if source.tool == "codex" and path.name.endswith(".jsonl.zst"):
                logical = logical_jsonl(path)
                try:
                    if logical.is_file() or not path.resolve().is_relative_to(root):
                        continue
                except OSError:
                    continue
                yield logical
                continue
            if not path.is_file() or path.suffix not in (".jsonl", ".txt"):
                continue
            yield path

    @staticmethod
    def _same_container(checkpoint, stat, identity):
        return (
            checkpoint.get("storage") == "zstd"
            and checkpoint.get("container_size") == stat.st_size
            and checkpoint.get("container_mtime") == stat.st_mtime_ns
            and checkpoint.get("container_identity") == identity
        )

    @staticmethod
    def check_boundary(source, path):
        if source.authorized_root:
            allowed = Path(source.authorized_root)
            if (f'{allowed.stat().st_dev}:{allowed.stat().st_ino}' != source.root_identity
                    or not path.resolve().is_relative_to(allowed) or path.is_symlink()):
                raise ValueError('discovered source left its authorized root')

    def _drop_source_backlog(self, source) -> None:
        self.scheduler.drop_source(f"{source.tool}:{self._resolve_root(source.path)}")
        if source.authorized_root:
            auth_key = f"{source.tool}:{self._resolve_root(source.authorized_root)}"
            self.scheduler.drop_source(auth_key)

    def _commit_authorized(self, source, path) -> tuple[bool, str]:
        if source.project_id:
            row = self.store.db.execute(
                "SELECT enabled FROM projects WHERE id=?", (source.project_id,)
            ).fetchone()
            if row is None or row[0] != 1:
                return False, "paused"
        if source.authorized_root:
            try:
                self.check_boundary(source, path)
            except (ValueError, OSError):
                return False, "revoked"
            if not self.store.db.execute(
                "SELECT 1 FROM discovery_roots d JOIN projects p ON p.id=d.project_id "
                "WHERE d.project_id=? AND d.tool=? AND d.root=? AND d.identity=? AND d.enabled=1 AND p.enabled=1",
                (source.project_id, source.tool, source.authorized_root, source.root_identity),
            ).fetchone():
                return False, "revoked"
        return True, ""

    @staticmethod
    def key(source, path):
        return source.tool + ":" + str(path.resolve())

    @staticmethod
    def fallback_session(path):
        return path.stem + ":" + hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:12]

    def _diagnostic(self, source, path, status, detail, *, key=None, **metadata):
        self.store.diagnostic(
            key or self.key(source, path), status, detail, tool=source.tool, path=str(path),
            project_ids=[source.project_id] if source.project_id else [], **metadata,
        )

    def _physical_log(self, source, path):
        if path.is_file() and not path.is_symlink():
            return path, False
        if source.tool == "codex":
            archived = archived_codex(path)
            if archived is not None:
                return archived, True
        return path, False

    def _sync_via_adapter(self, adapter, source, path, *, cp_cache=None):
        """Unified capture sync path routing every registered agent through CaptureAdapter."""
        root = self._resolve_root(source.authorized_root or source.path)
        if root.is_file():
            root = root.parent
        resolved_str = (
            str(path)
            if (cp_cache is not None and path.is_absolute() and not source.authorized_root)
            else str(path.resolve())
        )
        key = source.tool + ":" + resolved_str
        cp = cp_cache.get(key, {}) if cp_cache is not None else self.store.checkpoint(key)
        if cp.get("quarantined"):
            detail = (
                "自定义 JSONL 日志须增量追加，文件改写或替换已隔离。"
                if source.custom_spec
                else "source rewrite after deletion needs explicit re-registration"
            )
            self._diagnostic(source, path, "quarantined", detail, key=key)
            return False

        is_antigravity = source.tool == "antigravity"
        physical, compressed = self._physical_log(source, path)
        if not physical.is_file():
            raise FileNotFoundError(path)
        if compressed:
            self.check_boundary(source, physical)
        if source.tool == "codex" and path.suffix == ".jsonl" and not cp.get("lineage_noted"):
            self._note_codex_lineage(path)

        stat = physical.stat()
        identity = f"{stat.st_dev}:{stat.st_ino}"
        native_sid = self.fallback_session(path)
        parent_id = ""
        summary_db_mtime = None
        if is_antigravity:
            cur = path.parent
            native_sid = cur.name
            while cur != root and cur.is_relative_to(root):
                if cur.name not in (".system_generated", "logs"):
                    native_sid = cur.name
                    break
                cur = cur.parent
            _summary_paths, parent_id, summary_db_mtime = lookup_antigravity_summary(root, native_sid)

        parser_changed = (
            bool(cp) and source.tool == "cursor" and cp.get("parser_version", 1) < CURSOR_PARSER_VERSION
        )
        refreshing = parser_changed or bool(cp.get("parser_refresh", False))
        container_matches = compressed and self._same_container(cp, stat, identity)
        if container_matches and cp.get("archive_complete") and not refreshing:
            self.store.ingest.clear_diagnostic(key, detail="日志文件暂不可用。")
            return False
        if (
            not compressed
            and not refreshing
            and cp.get("size") == stat.st_size
            and cp.get("mtime") == stat.st_mtime_ns
            and (
                not is_antigravity
                or cp.get("confidence") == "exact"
                or cp.get("summary_db_mtime") == summary_db_mtime
            )
        ):
            self.store.ingest.clear_diagnostic(key, detail="日志文件暂不可用。")
            return False

        if source.project_id and not any(
            p["id"] == source.project_id and p["enabled"] for p in self.store.list_projects()
        ):
            self._diagnostic(source, path, "paused", "project paused or removed", key=key)
            return False
        if path.suffix == ".txt" and source.tool != "cursor":
            raise ValueError("text transcripts are supported for Cursor only")

        ad_source = self._adapter_source(source, root)
        if is_antigravity:
            hint = adapter.resolve(ad_source, SessionRef("antigravity", key, str(path), "", str(path)))
        else:
            hint = adapter.resolve(ad_source, SessionRef(source.tool, key, str(path), native_sid, str(path)))

        anchor = cp.get("refresh_anchor") if refreshing else None
        if parser_changed and cp.get("offset", 0):
            anchor = {"offset": cp["offset"], "hash": cp["prefix_hash"]}
        if anchor and not self._refresh_stable(source, key, cp, path, anchor):
            return False

        # Preserve strict cursor text snapshot quarantine on deletion.
        if path.suffix == ".txt" and source.tool == "cursor" and cp:
            with self.store.lock:
                excluded = self.store.db.execute(
                    "SELECT 1 FROM exclusions WHERE session_id=? LIMIT 1",
                    (source.tool + ":" + native_sid,),
                ).fetchone()
            if excluded:
                self._diagnostic(source, path, "quarantined", "text snapshot changed after deletion")
                return False

        session_ref = SessionRef(
            agent_id=source.tool,
            source_key=key,
            path=str(path),
            native_session_id=native_sid,
            compressed=compressed,
            physical_path=str(physical),
            hint=hint,
        )
        legacy_cp = checkpoint_from_legacy_dict(key, source.tool, cp) if cp else None
        if hasattr(adapter, "record_limit"):
            adapter.record_limit = self.record_limit
        if is_antigravity:
            batch = adapter.read(ad_source, session_ref, legacy_cp)
        else:
            batch = adapter.read(ad_source, session_ref, legacy_cp, stop=self.stop, prefix_hash_fn=prefix_hash)

        new_cp = checkpoint_to_legacy_dict(batch.candidate_checkpoint)
        rewritten = bool(new_cp.pop("rewritten", False))
        did_parser_change = bool(new_cp.pop("parser_changed", False))
        finished = bool(new_cp.get("finished"))

        if rewritten:
            if source.custom_spec:
                with self.store.transaction():
                    self.store.save_checkpoint(key, {**cp, "quarantined": True})
                self._diagnostic(
                    source, path, "quarantined",
                    "自定义 JSONL 日志须增量追加，文件改写或替换已隔离。", key=key,
                )
                return False
            sid = cp.get("session", native_sid)
            with self.store.lock:
                excluded = self.store.db.execute(
                    "SELECT 1 FROM exclusions WHERE session_id=? OR instr(native_key,?)=1 LIMIT 1",
                    (source.tool + ":" + sid, f"source:{resolved_str}:v"),
                ).fetchone()
            if excluded:
                with self.store.transaction():
                    self.store.save_checkpoint(key, {**cp, "quarantined": True})
                self._diagnostic(
                    source, path, "quarantined",
                    "rewritten source has deleted messages; inspect first", key=key,
                )
                return False
            if source.tool == "codex" and path.suffix == ".jsonl":
                self._note_codex_lineage(path)
            anchor = None

        if anchor and not self._refresh_stable(source, key, cp, path, anchor):
            return False

        oversized = [(d["offset"], d["context"]) for d in batch.diagnostics if d.get("code") == "oversized_record"]
        malformed = [d["offset"] for d in batch.diagnostics if d.get("code") == "invalid_transcript"]
        uncertain_messages = sum(1 for d in batch.diagnostics if d.get("code") == "uncertain_context")
        unknown_format = [d for d in batch.diagnostics if d.get("code") == "unknown_format"]

        with self.store.transaction():
            ok, reason = self._commit_authorized(source, path)
            if not ok:
                if reason == "paused":
                    self._diagnostic(source, path, "paused", "project paused or removed", key=key)
                self._drop_source_backlog(source)
                return False
            if is_antigravity and parent_id and hint.confidence == "exact":
                self.store.note_session("antigravity", native_sid, kind="subagent", parent_session=parent_id)
            route_cache = {}
            for ev in batch.events:
                event = Event(
                    role=ev.role,
                    text=ev.content,
                    native_id=ev.native_event_id,
                    timestamp=ev.timestamp or "",
                    session_id=ev.native_session_id,
                    cwd=ev.cwd,
                    evidence=dict(ev.evidence),
                )
                self._save(
                    source, path, event, ev.source_order, batch.candidate_checkpoint.generation,
                    {"session": ev.native_session_id, "cwd": ev.cwd},
                    repair_topics=refreshing or (path.suffix == ".txt" and parser_changed),
                    resolved_str=resolved_str, route_cache=route_cache,
                )
            if not is_antigravity:
                new_cp["skipped"] = self._save_skips(
                    source, path, key, cp, oversized, uncertain_messages,
                    rewritten or did_parser_change,
                )
                if source.tool == "codex" and path.suffix == ".jsonl":
                    new_cp["lineage_noted"] = True
                if source.tool == "claude" or source.custom_spec:
                    previous = {} if rewritten else cp.get("malformed", {})
                    if malformed:
                        previous = {
                            "count": previous.get("count", 0) + len(malformed),
                            "offsets": [*previous.get("offsets", []), *malformed][-16:],
                        }
                        self._diagnostic(
                            source, path, "warning",
                            "已跳过无法解析的日志记录。"
                            if source.custom_spec
                            else "已跳过无法解析的 Claude Code 日志记录。",
                            key=f"malformed:{key}", code="invalid_transcript",
                            skipped_count=previous["count"], skipped_offsets=previous["offsets"],
                        )
                    elif rewritten:
                        self.store.ingest.clear_diagnostic(f"malformed:{key}")
                    new_cp["malformed"] = previous
                if new_cp.get("parser_refresh") and anchor:
                    new_cp["refresh_anchor"] = anchor
            elif unknown_format or malformed or oversized:
                diag_list = (
                    unknown_format
                    or [d for d in batch.diagnostics if d.get("code") == "invalid_transcript"]
                    or [d for d in batch.diagnostics if d.get("code") == "oversized_record"]
                )
                diag_code = diag_list[0].get("code", "unknown_format")
                diag_message = (
                    "已跳过超长 Antigravity 日志记录。"
                    if diag_code == "oversized_record"
                    else "已跳过无法解析或未知格式的 Antigravity 日志记录。"
                )
                self._diagnostic(
                    source, path, "warning", diag_message,
                    key=f"malformed:{key}", code=diag_code,
                    skipped_count=len(diag_list),
                )
            if is_antigravity:
                if summary_db_mtime is not None:
                    new_cp["summary_db_mtime"] = summary_db_mtime
                new_cp["confidence"] = hint.confidence
            if not compressed and finished:
                new_cp.update(size=stat.st_size, mtime=stat.st_mtime_ns)
            self.store.save_checkpoint(key, new_cp)
            if path.suffix == ".txt" and source.tool == "cursor":
                self._diagnostic(source, path, "caught_up", "text export; no tool execution evidence in this format")
            else:
                self._diagnostic(
                    source, path,
                    "caught_up" if finished else "backfilling" if batch.has_more else "pending",
                    "" if finished else "waiting for complete records or next batch",
                    key=key,
                )
        return batch.has_more

    def _sync(self, source, path, *, cp_cache=None):
        self.check_boundary(source, path)
        adapter = self._capture_adapter_for(source)
        if adapter is not None:
            return self._sync_via_adapter(adapter, source, path, cp_cache=cp_cache)
        if source.tool == "antigravity":
            self._diagnostic(
                source, path, "error",
                "Antigravity 采集需要统一适配器注册表。",
                code="adapter_unavailable",
            )
            return False
        physical, compressed = self._physical_log(source, path)
        if not physical.is_file():
            raise FileNotFoundError(path)
        if compressed:
            self.check_boundary(source, physical)

        def open_log():
            if source.custom_spec:
                return open_custom_log(path, Path(source.authorized_root), source.root_identity)
            if compressed:
                return open_transcript(path)
            return path.open("rb")

        def current_prefix(count):
            if compressed or source.custom_spec:
                return prefix_hash(path, count, self.stop, opener=open_log)
            return prefix_hash(path, count, self.stop)

        resolved_str = str(path) if (cp_cache is not None and path.is_absolute() and not source.authorized_root) else str(path.resolve())
        key = source.tool + ":" + resolved_str
        cp = cp_cache.get(key, {}) if cp_cache is not None else self.store.checkpoint(key)
        stat = physical.stat()
        identity = f"{stat.st_dev}:{stat.st_ino}"
        parser_changed = (
            bool(cp) and source.tool == "cursor" and cp.get("parser_version", 1) < CURSOR_PARSER_VERSION
        )
        refreshing = parser_changed or cp.get("parser_refresh", False)
        if cp.get("quarantined"):
            detail = ("自定义 JSONL 日志须增量追加，文件改写或替换已隔离。" if source.custom_spec
                      else "source rewrite after deletion needs explicit re-registration")
            self._diagnostic(source, path, "quarantined", detail, key=key)
            return
        if source.tool == "codex" and path.suffix == ".jsonl" and not cp.get("lineage_noted"):
            self._note_codex_lineage(path)
        container_matches = compressed and self._same_container(cp, stat, identity)
        if container_matches and cp.get("archive_complete") and not refreshing:
            self.store.ingest.clear_diagnostic(key, detail="日志文件暂不可用。")
            return
        if not compressed and not refreshing and cp.get("size") == stat.st_size and cp.get("mtime") == stat.st_mtime_ns:
            self.store.ingest.clear_diagnostic(key, detail="日志文件暂不可用。")
            return
        if source.project_id and not any(
            p["id"] == source.project_id and p["enabled"] for p in self.store.list_projects()
        ):
            self._diagnostic(source, path, "paused", "project paused or removed", key=key)
            return
        if path.suffix == ".txt":
            if source.tool != "cursor":
                raise ValueError("text transcripts are supported for Cursor only")
            return self._snapshot(source, path, cp)
        offset = cp.get("offset", 0)
        if compressed:
            if container_matches or not offset:
                rewritten = False
            else:
                digest, complete = prefix_digest(open_log, offset, self.stop)
                rewritten = bool(cp) and (not complete or digest != cp.get("prefix_hash"))
        else:
            rewritten = bool(cp) and (
                stat.st_size < offset
                or cp.get("identity") != identity
                or current_prefix(offset) != cp.get("prefix_hash")
            )
        sid = cp.get("session", self.fallback_session(path))
        if rewritten:
            if source.custom_spec:
                with self.store.transaction():
                    self.store.save_checkpoint(key, {**cp, "quarantined": True})
                self._diagnostic(source, path, "quarantined", "自定义 JSONL 日志须增量追加，文件改写或替换已隔离。", key=key)
                return
            with self.store.lock:
                excluded = self.store.db.execute(
                    "SELECT 1 FROM exclusions WHERE session_id=? OR instr(native_key,?)=1 LIMIT 1",
                    (source.tool + ":" + sid, f"source:{resolved_str}:v"),
                ).fetchone()
            if excluded:
                with self.store.transaction():
                    self.store.save_checkpoint(key, {**cp, "quarantined": True})
                self._diagnostic(source, path, "quarantined", "rewritten source has deleted messages; inspect first", key=key)
                return
            offset = 0
            if source.tool == "codex" and path.suffix == ".jsonl":
                self._note_codex_lineage(path)
        anchor = cp.get("refresh_anchor") if refreshing else None
        if parser_changed and not rewritten and cp.get("offset", 0):
            anchor = {"offset": cp["offset"], "hash": cp["prefix_hash"]}
        if rewritten:
            anchor = None
        if parser_changed:
            offset = 0  # Parser-only replays keep the same source generation and byte-position identities.
        if anchor and not self._refresh_stable(source, key, cp, path, anchor):
            return
        generation = cp.get("generation", 0) + int(rewritten)
        context = {
            "session": sid if offset else self.fallback_session(path),
            "cwd": cp.get("cwd", "") if offset else "",
            "session_known": cp.get("session_known", True) if offset else True,
            "cwd_known": cp.get("cwd_known", True) if offset else True,
        }
        events, end = [], offset
        oversized = []
        malformed = []
        uncertain_messages = 0
        consumed = hashlib.sha256()
        hit_eof = False
        self.check_boundary(source, path)
        with open_log() as f:
            self.check_boundary(source, path)
            remaining = offset
            while remaining:
                if self.stop.is_set():
                    return
                piece = f.read(min(65536, remaining))
                if not piece:
                    raise ValueError("source shortened during read; retry next scan")
                consumed.update(piece)
                remaining -= len(piece)
            if offset and consumed.hexdigest() != cp.get("prefix_hash"):
                raise ValueError("consumed prefix changed during read; retry source validation")
            while end - offset < 512 * 1024:
                if self.stop.is_set():
                    return
                start = f.tell()
                raw = f.readline(self.record_limit + 1)
                if not raw:
                    hit_eof = True
                    break
                if len(raw) > self.record_limit:
                    limit = f.tell() + UNCOMPRESSED_LINE_CEILING if compressed else stat.st_size
                    recovered = read_oversized_line(source.tool, f, raw, consumed, limit)
                    if recovered is None:
                        break
                    consumed, fields = recovered
                    end = f.tell()
                    if source.custom_spec:
                        oversized.append((start, {"session_known": False, "cwd_known": False}))
                        continue
                    if fields is None:
                        context["session_known"] = context["cwd_known"] = False
                    else:
                        for field, value in fields.items():
                            context[field] = value
                            context[field + "_known"] = True
                    oversized.append((start, dict(context)))
                    continue
                if not raw.endswith(b"\n"):
                    break
                consumed.update(raw)
                end = f.tell()
                if not raw.strip():
                    continue
                if source.custom_spec:
                    try:
                        custom_event = parse_custom_record(raw, source.custom_spec)
                    except (ValueError, RecursionError):
                        malformed.append(start)
                        continue
                    if custom_event:
                        events.append((custom_event, start, {'session': custom_event.session_id, 'cwd': custom_event.cwd}))
                    continue
                if source.tool == "claude":
                    try:
                        record_events = parse_claude_record(raw)
                    except (ValueError, RecursionError):
                        # Each later Claude message supplies its own session and cwd.
                        # Checkpoint only complete lines so a partial append can finish.
                        malformed.append(start)
                        continue
                else:
                    event = parse_record(source.tool, raw.decode("utf-8-sig"))
                    record_events = [event] if event else []
                for event in record_events:
                    if event.session_id and (context["session_known"] or "\0" not in event.session_id):
                        context["session"] = event.session_id
                        context["session_known"] = True
                    if event.cwd and (context["cwd_known"] or absolute_cwd(event.cwd)):
                        context["cwd"] = event.cwd
                        context["cwd_known"] = True
                    if event.role != "metadata":
                        if context["session_known"] and context["cwd_known"]:
                            events.append((event, start, dict(context)))
                        else:
                            uncertain_messages += 1
        read_hash = consumed.hexdigest()
        finished = hit_eof if compressed else end == stat.st_size
        if current_prefix(end) != read_hash:
            raise ValueError("source changed during read; retry next scan")
        if anchor and not self._refresh_stable(source, key, cp, path, anchor):
            return
        more = (not finished) and end - offset >= 512 * 1024
        with self.store.transaction():
            ok, reason = self._commit_authorized(source, path)
            if not ok:
                if reason == "paused":
                    self._diagnostic(source, path, "paused", "project paused or removed", key=key)
                self._drop_source_backlog(source)
                return False
            route_cache = {}
            for event, start, ctx in events:
                self._save(
                    source, path, event, start, generation, ctx,
                    repair_topics=refreshing, resolved_str=resolved_str, route_cache=route_cache,
                )
            skipped = self._save_skips(source, path, key, cp, oversized, uncertain_messages,
                                       rewritten or parser_changed)
            new_cp = {
                "offset": end,
                "prefix_hash": read_hash,
                "identity": identity,
                "generation": generation,
                "parser_version": CURSOR_PARSER_VERSION if source.tool == "cursor" else 1,
                "parser_refresh": bool(refreshing and not finished),
                "skipped": skipped,
                **context,
            }
            if source.tool == "codex" and path.suffix == ".jsonl":
                new_cp["lineage_noted"] = True
            if source.tool == "claude" or source.custom_spec:
                previous = {} if rewritten else cp.get("malformed", {})
                if malformed:
                    previous = {
                        "count": previous.get("count", 0) + len(malformed),
                        "offsets": [*previous.get("offsets", []), *malformed][-16:],
                    }
                    self._diagnostic(
                        source, path, "warning", "已跳过无法解析的日志记录。" if source.custom_spec
                        else "已跳过无法解析的 Claude Code 日志记录。",
                        key=f"malformed:{key}", code="invalid_transcript",
                        skipped_count=previous["count"], skipped_offsets=previous["offsets"],
                    )
                elif rewritten:
                    self.store.ingest.clear_diagnostic(f"malformed:{key}")
                new_cp["malformed"] = previous
            if new_cp["parser_refresh"] and anchor:
                new_cp["refresh_anchor"] = anchor
            if compressed:
                new_cp.update(
                    storage="zstd", container_size=stat.st_size, container_mtime=stat.st_mtime_ns,
                    container_identity=identity, archive_complete=finished,
                )
            elif finished:
                new_cp.update(size=stat.st_size, mtime=stat.st_mtime_ns)
            self.store.save_checkpoint(key, new_cp)
            self._diagnostic(
                source, path,
                "caught_up" if finished else "backfilling" if more else "pending",
                "" if finished else "waiting for complete records or next batch",
                key=key,
            )
        return more

    def _note_codex_lineage(self, path):
        """Read only the first record. A full replay would assign topics again."""
        try:
            with open_transcript(path) as handle:
                raw = handle.readline(self.record_limit + 1)
        except OSError:
            return
        if not raw or len(raw) > self.record_limit or not raw.endswith(b"\n"):
            return
        try:
            event = parse_record("codex", raw.decode("utf-8-sig"))
        except ValueError:
            return
        if not event or not event.session_id:
            return
        self.store.note_session(
            "codex",
            event.session_id,
            kind=event.kind,
            parent_session=event.parent_session_id,
            agent_label=event.agent_label,
        )

    def _refresh_stable(self, source, key, checkpoint, path, anchor):
        if prefix_hash(path, anchor["offset"], self.stop) == anchor["hash"]:
            return True
        with self.store.transaction():
            self.store.save_checkpoint(key, {**checkpoint, "quarantined": True})
        self._diagnostic(source, path, "quarantined", "source changed during parser refresh; inspect before replay")
        return False

    def _save_skips(self, source, path, key, checkpoint, oversized, uncertain_messages, reset):
        previous = checkpoint.get("skipped", {})
        skipped = {} if reset else dict(previous)
        if reset:
            for project_id in previous:
                self.store.ingest.clear_diagnostic(f"oversized:{key}:{project_id}")
        changed = set()
        for position, context in oversized:
            project_id = self._skip_project(source, context, path) or ""
            old = skipped.get(project_id, {})
            skipped[project_id] = {
                **old,
                "count": old.get("count", 0) + 1,
                "offsets": [*old.get("offsets", []), position][-16:],
            }
            changed.add(project_id)
        if uncertain_messages:
            old = skipped.get("", {})
            skipped[""] = {**old, "uncertain": old.get("uncertain", 0) + uncertain_messages}
            changed.add("")
        for project_id in changed:
            info = skipped[project_id]
            self.store.diagnostic(
                f"oversized:{key}:{project_id}", "warning", "日志包含超长记录或归属不明的消息。",
                tool=source.tool, path=str(path), project_ids=[project_id] if project_id else [],
                code="oversized_record", skipped_count=info.get("count", 0), skipped_offsets=info.get("offsets", []),
                uncertain_count=info.get("uncertain", 0),
            )
        return skipped

    def _skip_project(self, source, context, path=None):
        if not (context["session_known"] and context["cwd_known"]):
            return None
        if not self._valid_source_cwd(source, context["cwd"]):
            return None
        project_id, _, _ = route(self.store, source, context, path)
        return project_id if self._project_allowed(source, project_id) else None

    @staticmethod
    def _project_allowed(source, project_id):
        allowed = ((source.project_filter,) if isinstance(source.project_filter, str)
                   else source.project_filter)
        return allowed is None or project_id in allowed

    @staticmethod
    def _valid_source_cwd(source, cwd):
        shared_builtin = source.authorized_root and source.tool in ('codex', 'claude', 'antigravity')
        shared_custom = source.custom_spec and source.custom_spec['source']['routing'] == 'cwd'
        return not (shared_builtin or shared_custom) or (isinstance(cwd, str) and absolute_cwd(cwd))

    def _save(self, source, path, event, position, generation, context, repair_topics=False,
              resolved_str=None, route_cache=None):
        cwd = event.cwd if source.custom_spec else event.cwd or context.get("cwd")
        if not self._valid_source_cwd(source, cwd):
            return
        cache_key = (cwd, context.get("session"))
        if route_cache is not None and cache_key in route_cache:
            pid, binding, valid = route_cache[cache_key]
        else:
            pid, binding, valid = route(self.store, source, dict(context, cwd=cwd), path)
            if route_cache is not None:
                route_cache[cache_key] = (pid, binding, valid)
        if binding and not self._project_allowed(source, pid):
            # Checkpoints are shared by path. Let the authorized source consume this batch.
            raise ValueError("managed session outside source scope")
        if not valid or not self._project_allowed(source, pid):
            return  # Never persist foreign-project bodies in unassigned or other projects.
        path_str = resolved_str if resolved_str is not None else str(path.resolve())
        native = (
            event.native_id
            if event.native_id and event.native_id not in (":call", ":output")
            else (f"source:{path_str}:v{generation}:{position}")
        )
        if not pid:
            self.store.hold_unassigned(
                source.tool + ":" + path_str,
                {
                    "session": context["session"],
                    "tool": source.tool,
                    "native_key": native,
                    "role": event.role,
                    "text": event.text,
                    "source": path_str,
                    "position": position,
                    "timestamp": event.timestamp,
                    "evidence": event.evidence,
                },
            )
            return
        mid = self.store.add_message(
            pid,
            context["session"],
            source.tool,
            native,
            event.role,
            event.text,
            source=path_str,
            position=position,
            timestamp=event.timestamp,
            evidence=event.evidence,
        )
        if mid:
            if binding:
                link_source_event(self.store, binding, native, mid)
            if repair_topics:
                self.store.discard_cursor_wrapper_topics(pid, mid)
            self.store.assign_topic(
                pid, mid, role=event.role, text=event.text, session_id=f"{source.tool}:{context['session']}"
            )

    def _snapshot(self, source, path, cp):
        self.check_boundary(source, path)
        stat = path.stat()
        if stat.st_size > self.record_limit:
            raise ValueError("Cursor text snapshot exceeds record limit; use JSONL or narrower export")
        text = path.read_text(encoding="utf-8-sig")
        after = path.stat()
        if (stat.st_size, stat.st_mtime_ns, stat.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
            raise ValueError("snapshot changed during read; retry next scan")
        events = parse_cursor_text(text)
        sid = self.fallback_session(path)
        key = self.key(source, path)
        with self.store.lock:
            excluded = cp and self.store.db.execute(
                "SELECT 1 FROM exclusions WHERE session_id=? LIMIT 1", (source.tool + ":" + sid,)
            ).fetchone()
        if excluded:
            self._diagnostic(source, path, "quarantined", "text snapshot changed after deletion")
            return
        with self.store.transaction():
            for index, event in enumerate(events):
                self._save(
                    source,
                    path,
                    event,
                    index,
                    0,
                    {"session": sid, "cwd": ""},
                    repair_topics=bool(cp) and cp.get("parser_version", 1) < CURSOR_PARSER_VERSION,
                )
            self.store.save_checkpoint(
                key,
                {"size": stat.st_size, "mtime": stat.st_mtime_ns, "parser_version": CURSOR_PARSER_VERSION},
            )
        self._diagnostic(source, path, "caught_up", "text export; no tool execution evidence in this format")

    async def _scan(self):
        async with self._scan_lock:
            while not self.stop.is_set():
                more = await asyncio.to_thread(self.scan_once)
                if not more or self.stop.is_set():
                    break
                await asyncio.sleep(0)

    async def run(self):
        await self._scan()
        roots, watcher = None, None
        changed = self.scan_requested
        on_macos = sys.platform == "darwin"
        rescan_seconds = MACOS_RESCAN_SECONDS if on_macos else 60
        watcher_backoff = self._watcher_backoff_base
        watcher_retry_at = 0.0
        watcher_had_error = False

        def current_roots():
            paths = [s.path for s in self.sources if s.enabled]
            if self.discovery:
                with self.store.lock:
                    paths.extend(self.discovery.watch_roots())
            if self.scout:
                paths.extend(self.scout.watch_roots())
            return tuple(sorted({str(Path(p).resolve().parent if Path(p).is_file() else Path(p).resolve())
                                 for p in paths if Path(p).exists()}))

        async def watch(paths):
            nonlocal watcher_backoff, watcher_retry_at, watcher_had_error
            try:
                async for changes in awatch(
                    *paths,
                    # Cancelling awatch sets its stop event. Keep it local to this watcher.
                    debounce=2000,
                    step=200,
                    # FSEvents can miss writes in background app sessions.
                    force_polling=True if on_macos else None,
                    watch_filter=lambda change, path: path.endswith((".jsonl", ".txt", ".jsonl.zst")),
                ):
                    if watcher_had_error:
                        watcher_had_error = False
                        watcher_backoff = self._watcher_backoff_base
                        await asyncio.to_thread(self.store.ingest.clear_diagnostic, "watcher")
                    if self.targeted_scheduling:
                        await asyncio.to_thread(self.enqueue_changed_paths, [p for _, p in changes])
                    else:
                        changed.set()
            except Exception as exc:
                self.store.diagnostic("watcher", "error", str(exc))
                if self.targeted_scheduling:
                    for root_path in paths:
                        self.scheduler.mark_root_rescan(root_path)
                    self._targeted_ready.set()
                changed.set()
                watcher_had_error = True
                watcher_retry_at = asyncio.get_running_loop().time() + watcher_backoff
                watcher_backoff = min(watcher_backoff * 2.0, self._watcher_backoff_max)

        last_scan = asyncio.get_running_loop().time()
        try:
            while not self.stop.is_set():
                now = asyncio.get_running_loop().time()
                selected = await asyncio.to_thread(current_roots)
                if selected != roots:
                    if watcher:
                        watcher.cancel()
                        with suppress(asyncio.CancelledError):
                            await watcher
                    roots = selected
                    watcher_backoff = self._watcher_backoff_base
                    watcher_retry_at = 0.0
                    watcher_had_error = False
                    watcher = asyncio.create_task(watch(roots)) if roots else None
                    changed.set()
                elif roots and (watcher is None or watcher.done()) and not self.stop.is_set():
                    if now >= watcher_retry_at:
                        watcher = asyncio.create_task(watch(roots))
                        changed.set()
                        if self.targeted_scheduling:
                            self._targeted_ready.set()
                if self.targeted_scheduling and self._targeted_ready.is_set():
                    self._targeted_ready.clear()
                    async with self._scan_lock:
                        outcome = await asyncio.to_thread(self.sync_targeted)
                    if outcome.get("more"):
                        self._targeted_ready.set()
                    if outcome.get("recovered"):
                        last_scan = asyncio.get_running_loop().time()
                if changed.is_set() or asyncio.get_running_loop().time() - last_scan >= rescan_seconds:
                    changed.clear()
                    await self._scan()
                    last_scan = asyncio.get_running_loop().time()
                now = asyncio.get_running_loop().time()
                wait_s = 1.0
                if roots and (watcher is None or watcher.done()) and watcher_retry_at > now:
                    wait_s = min(wait_s, max(0.02, watcher_retry_at - now))
                try:
                    await asyncio.wait_for(self.stop.wait(), timeout=wait_s)
                except TimeoutError:
                    pass
        finally:
            self.stop.set()
            if watcher:
                watcher.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher
