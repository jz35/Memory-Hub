"""File notifications are hints. Transactional checkpoints and rescans provide recovery."""

import asyncio
from contextlib import suppress
from dataclasses import replace
from fnmatch import fnmatch
import gc
import hashlib
import inspect
import json
import os
from pathlib import Path
import sys
import time

from watchfiles import awatch

from ..models import Event
from ..modules.agents.public import (
    AdapterSource,
    AgentRegistry,
    build_default_agent_registry,
    checkpoint_from_legacy_dict,
    checkpoint_to_legacy_dict,
    from_legacy_source,
)
from .codex_archive import logical_jsonl
from .oversized_records import absolute_cwd
from .targeted_scheduler import TargetedScheduler
from .task_sessions import link_source_event, route

MACOS_RESCAN_SECONDS = 10
DEFAULT_HEALTHY_RESCAN_SECONDS = 300.0
DEGRADED_RESCAN_SECONDS = 15.0
RACY_MTIME_WINDOW_NS = 50_000_000
SCAN_BATCH_MAX_FILES = 25
SCAN_BATCH_MAX_EVENTS = 2500
SCAN_BATCH_MAX_BYTES = 4 * 1024 * 1024
BULK_SCAN_BATCH_MAX_FILES = 100
BULK_SCAN_BATCH_MAX_EVENTS = 10000
BULK_SCAN_BATCH_MAX_BYTES = 16 * 1024 * 1024
_DEFAULT_WATCH_GLOBS = ("*.jsonl", "*.txt", "*.jsonl.zst")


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
        scheduler: TargetedScheduler | None = None,
        registry: AgentRegistry | None = None,
        rescan_seconds: float | None = None,
        watch_debounce_ms: int = 150,
        watch_step_ms: int = 50,
        root_poll_seconds: float = 5.0,
    ):
        self.store, self.sources, self.record_limit = store, sources, record_limit
        self.discovery, self.scout = discovery, scout
        self.scheduler = scheduler or TargetedScheduler()
        self.registry = registry if registry is not None else build_default_agent_registry(store=store)
        self.rescan_seconds = rescan_seconds
        self.watch_debounce_ms = max(10, int(watch_debounce_ms))
        self.watch_step_ms = max(10, int(watch_step_ms))
        self.root_poll_seconds = max(0.05, float(root_poll_seconds))
        self.stop = asyncio.Event()
        self._scan_lock = asyncio.Lock()
        self.scan_requested = asyncio.Event()
        self._targeted_ready = asyncio.Event()
        self._root_resolve_cache: dict[str, Path] = {}
        self._read_params_cache: dict[type, frozenset[str]] = {}
        self._scan_stat_cache: dict[str, object] = {}
        self._missing_diag_keys: set[str] | None = None
        self._watcher_backoff_base = 0.5
        self._watcher_backoff_max = 30.0

    def _capture_adapter_for(self, source):
        if self.registry is None:
            return None
        return self.registry.resolve_capture_for_source(source.tool, source.custom_spec)

    def _read_extra_kwargs(self, adapter) -> dict:
        cls = type(adapter)
        params = self._read_params_cache.get(cls)
        if params is None:
            try:
                params = frozenset(inspect.signature(adapter.read).parameters)
            except (TypeError, ValueError):
                params = frozenset()
            self._read_params_cache[cls] = params
        extra = {}
        if "stop" in params:
            extra["stop"] = self.stop
        if "prefix_hash_fn" in params:
            extra["prefix_hash_fn"] = prefix_hash
        return extra

    @staticmethod
    def _adapter_source(source, root: Path) -> AdapterSource:
        return from_legacy_source(source, resolved_root=root)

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

    def _active_watch_globs(self) -> tuple[str, ...]:
        globs: set[str] = set()
        for source in self._active_sources():
            adapter = self._capture_adapter_for(source)
            if adapter is None:
                continue
            try:
                root = self._resolve_root(source.path)
                spec = adapter.watch_spec(self._adapter_source(source, root))
                globs.update(spec.include_globs)
                if spec.supports_archives:
                    globs.add("*.jsonl.zst")
            except (OSError, ValueError):
                continue
        return tuple(sorted(globs)) if globs else _DEFAULT_WATCH_GLOBS

    def _match_sources_for_path(self, candidate: Path, sources, root_cache=None):
        matched = []
        is_archive = candidate.name.endswith(".jsonl.zst")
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
            if is_archive:
                adapter = self._capture_adapter_for(source)
                if adapter is not None:
                    spec = adapter.watch_spec(self._adapter_source(source, root))
                    if spec.supports_archives and logical_jsonl(candidate) == root:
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
                if adapter is None:
                    self._diagnostic(
                        source, resolved, "error",
                        f"采集适配器不可用: {source.tool}",
                        code="adapter_unavailable",
                    )
                    continue
                spec = adapter.watch_spec(self._adapter_source(source, root))
                if not spec.matches_path(resolved):
                    continue
                logical = (
                    logical_jsonl(resolved)
                    if (spec.supports_archives and resolved.name.endswith(".jsonl.zst"))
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
        while processed < max_files and not self.stop.is_set():
            round_limit = min(max_files - processed, self.scheduler.max_concurrent_sources)
            batch = self.scheduler.pop_batch(max_items=round_limit)
            if not batch:
                break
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
            self.scan_roots(overflow_roots)
        return {
            "processed": processed,
            "requeued": requeued,
            "recovered": recovered,
            "more": self.scheduler.has_pending(),
        }

    def scan_roots(self, target_roots) -> bool:
        """Rescan only active sources overlapping target_roots (falling back to full scan if none match)."""
        if self.stop.is_set():
            return False
        self._root_resolve_cache.clear()
        resolved_targets = []
        for raw in target_roots:
            try:
                resolved_targets.append(self._resolve_root(raw))
            except OSError:
                continue
        if not resolved_targets:
            return False
        sources = self._active_sources()
        matched = []
        for source in sources:
            try:
                src_root = self._resolve_root(source.path)
            except OSError:
                continue
            if any(
                src_root == tr or src_root.is_relative_to(tr) or tr.is_relative_to(src_root)
                for tr in resolved_targets
            ):
                matched.append(source)
        if not matched:
            return self.scan_once()
        return self._scan_sources(matched)

    def scan_once(self):
        if self.stop.is_set():
            return False
        self._root_resolve_cache.clear()
        snapshot = None
        if self.scout:
            try:
                snapshot = self.scout.scan()
            except (OSError, ValueError) as exc:
                self.store.diagnostic("auto-projects", "error", f"{type(exc).__name__}: {exc}")
        sources = self._active_sources(snapshot)
        return self._scan_sources(sources)

    def _scan_sources(self, sources):
        more = False
        self._scan_stat_cache = {}
        with self.store.lock:
            cp_cache = {
                row[0]: json.loads(row[1])
                for row in self.store.db.execute("SELECT source_id, state FROM checkpoints")
            }
            self._missing_diag_keys = {
                row[0]
                for row in self.store.db.execute(
                    "SELECT source_id FROM diagnostics WHERE detail=?", ("日志文件暂不可用。",)
                )
            }
            enabled_projects = {
                row[0]
                for row in self.store.db.execute("SELECT id FROM projects WHERE enabled=1")
            }
        prepared_batch: list[dict] = []
        batch_events = 0
        batch_bytes = 0
        bulk_mode = False
        try:
            for source in sources:
                if self.stop.is_set():
                    return False
                root = self._resolve_root(source.path)
                root_key = self.key(source, root) if source.authorized_root else "configured:" + self.key(source, root)
                physical_root, root_compressed = self._physical_log(source, root)
                archive = physical_root if root_compressed else None
                if not root.exists() and archive is None:
                    file_missing = bool(source.authorized_root) or root.suffix in (".jsonl", ".txt")
                    self._diagnostic(
                        source, root, "unavailable",
                        "日志文件暂不可用。" if file_missing else "来源路径暂不可用。",
                        key=root_key, code="file_missing" if file_missing else "source_missing",
                    )
                    continue
                try:
                    boundary = archive if archive is not None and not root.exists() else Path(source.path)
                    self.check_boundary(source, boundary)
                except (ValueError, OSError):
                    self._diagnostic(
                        source, root, "error", "来源已离开授权目录或授权目录发生变化。",
                        key=root_key, code="source_boundary",
                    )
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
                        prepared = self._prepare_sync(
                            source, path, cp_cache=cp_cache, enabled_projects=enabled_projects
                        )
                    except FileNotFoundError:
                        self._diagnostic(source, path, "unavailable", "日志文件暂不可用。", code="file_missing")
                        continue
                    except Exception as exc:
                        if self.stop.is_set() and isinstance(exc, InterruptedError):
                            return False
                        self._diagnostic(source, path, "error", f"{type(exc).__name__}: {exc}")
                        continue
                    if prepared is None:
                        continue
                    if prepared["rewritten"] or prepared["refreshing"] or prepared["is_snapshot"]:
                        if prepared_batch:
                            more = self._flush_prepared_batch(prepared_batch, cp_cache=cp_cache) or more
                            prepared_batch.clear()
                            batch_events = 0
                            batch_bytes = 0
                        more = self._flush_prepared_batch([prepared], cp_cache=cp_cache) or more
                        continue
                    prepared_batch.append(prepared)
                    batch_events += len(prepared["batch"].events)
                    batch_bytes += prepared["est_bytes"]
                    max_files = BULK_SCAN_BATCH_MAX_FILES if bulk_mode else SCAN_BATCH_MAX_FILES
                    max_events = BULK_SCAN_BATCH_MAX_EVENTS if bulk_mode else SCAN_BATCH_MAX_EVENTS
                    max_bytes = BULK_SCAN_BATCH_MAX_BYTES if bulk_mode else SCAN_BATCH_MAX_BYTES
                    if (
                        len(prepared_batch) >= max_files
                        or batch_events >= max_events
                        or batch_bytes >= max_bytes
                    ):
                        flushed_events = batch_events
                        more = self._flush_prepared_batch(prepared_batch, cp_cache=cp_cache) or more
                        prepared_batch.clear()
                        batch_events = 0
                        batch_bytes = 0
                        if not bulk_mode and flushed_events > 0 and not self.stop.is_set():
                            bulk_mode = True
                            db_obj = getattr(self.store, "database", None)
                            if db_obj is not None and hasattr(db_obj, "set_bulk_import_mode"):
                                db_obj.set_bulk_import_mode(True)
            if prepared_batch and not self.stop.is_set():
                more = self._flush_prepared_batch(prepared_batch, cp_cache=cp_cache) or more
                prepared_batch.clear()
            return more
        finally:
            prepared_batch.clear()
            cp_cache.clear()
            self._scan_stat_cache.clear()
            self._missing_diag_keys = None
            if bulk_mode:
                db_obj = getattr(self.store, "database", None)
                if db_obj is not None and hasattr(db_obj, "set_bulk_import_mode"):
                    db_obj.set_bulk_import_mode(False)
                gc.collect()

    def _iter_logs(self, source, root, archive):
        if root.is_file() or archive is not None:
            yield root
            return
        if not root.is_dir():
            return
        adapter = self._capture_adapter_for(source)
        if adapter is None:
            self._diagnostic(
                source, root, "error",
                f"采集适配器不可用: {source.tool}",
                code="adapter_unavailable",
            )
            return
        spec = adapter.watch_spec(self._adapter_source(source, root))
        ignore_dirs = set(spec.ignore_dirs)
        include_globs = spec.include_globs
        supports_archives = spec.supports_archives
        exclude_pairs = spec.exclude_if_sibling
        pending = [str(root)]
        while pending:
            if self.stop.is_set():
                return
            current = pending.pop()
            try:
                with os.scandir(current) as it:
                    entries = list(it)
            except OSError:
                continue
            dir_files: set[str] = set()
            file_entries = []
            for entry in entries:
                if self.stop.is_set():
                    return
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name not in ignore_dirs:
                            pending.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        dir_files.add(entry.name)
                        file_entries.append(entry)
                except OSError:
                    continue
            for entry in file_entries:
                if self.stop.is_set():
                    return
                name = entry.name
                if supports_archives and name.endswith(".jsonl.zst"):
                    if name[:-4] in dir_files:
                        continue
                    path = Path(entry.path)
                    try:
                        if not path.resolve().is_relative_to(root):
                            continue
                    except OSError:
                        continue
                    yield logical_jsonl(path)
                    continue
                if not any(fnmatch(name, pat) for pat in include_globs):
                    continue
                if exclude_pairs and any(name == tgt and sib in dir_files for tgt, sib in exclude_pairs):
                    continue
                try:
                    self._scan_stat_cache[entry.path] = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                yield Path(entry.path)

    @staticmethod
    def check_boundary(source, path):
        if source.authorized_root:
            allowed = Path(source.authorized_root)
            if (
                f"{allowed.stat().st_dev}:{allowed.stat().st_ino}" != source.root_identity
                or not path.resolve().is_relative_to(allowed)
                or path.is_symlink()
            ):
                raise ValueError("discovered source left its authorized root")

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
        adapter = self._capture_adapter_for(source)
        if adapter is None:
            return path, False
        physical_fn = getattr(adapter, "physical_path", None)
        if physical_fn is None:
            return path, False
        return physical_fn(path)

    def _persist_session_lineage(self, tool: str, session_ref, meta: dict) -> None:
        if not session_ref.native_session_id:
            return
        if (
            session_ref.parent_session_id
            or session_ref.kind != "main"
            or session_ref.agent_label
            or meta.get("note_session")
        ):
            self.store.note_session(
                tool,
                session_ref.native_session_id,
                kind=session_ref.kind,
                parent_session=session_ref.parent_session_id,
                agent_label=session_ref.agent_label,
            )

    def _prepare_sync(self, source, path, *, cp_cache=None, enabled_projects=None):
        """Stage 1: non-transactional boundary checks, stat skip, read, and rewrite detection."""
        self.check_boundary(source, path)
        adapter = self._capture_adapter_for(source)
        if adapter is None:
            self._diagnostic(
                source, path, "error",
                f"采集适配器不可用: {source.tool}",
                code="adapter_unavailable",
            )
            return None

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
        if cp_cache is not None and cp:
            cached_st = self._scan_stat_cache.get(resolved_str)
            fast_fn = getattr(adapter, "fast_unchanged", None)
            if cached_st is not None and fast_fn is not None and fast_fn(path, cached_st, cp):
                if self._missing_diag_keys is None or key in self._missing_diag_keys:
                    self.store.ingest.clear_diagnostic(key, detail="日志文件暂不可用。")
                    if self._missing_diag_keys is not None:
                        self._missing_diag_keys.discard(key)
                return None
        quarantine_on_rewrite = bool(getattr(adapter, "quarantine_on_rewrite", False))
        if cp.get("quarantined"):
            detail = (
                "自定义 JSONL 日志须增量追加，文件改写或替换已隔离。"
                if quarantine_on_rewrite
                else "source rewrite after deletion needs explicit re-registration"
            )
            self._diagnostic(source, path, "quarantined", detail, key=key)
            return None

        ad_source = self._adapter_source(source, root)
        prepare_fn = getattr(adapter, "prepare_session", None)
        if prepare_fn is not None:
            session_ref, meta = prepare_fn(ad_source, path, cp, source_key=key)
        else:
            physical, compressed = self._physical_log(source, path)
            from ..modules.agents.public import SessionRef

            session_ref = SessionRef(
                agent_id=source.tool,
                source_key=key,
                path=str(path),
                native_session_id=str(cp.get("session") or "") if cp else self.fallback_session(path),
                compressed=compressed,
                physical_path=str(physical),
            )
            session_ref = replace(session_ref, hint=adapter.resolve(ad_source, session_ref))
            meta = {}

        physical = Path(session_ref.physical_path) if session_ref.physical_path else path
        compressed = bool(session_ref.compressed)
        if not physical.is_file():
            raise FileNotFoundError(path)
        if compressed:
            self.check_boundary(source, physical)

        stat = physical.stat()
        identity = f"{stat.st_dev}:{stat.st_ino}"
        cp_fields = dict(meta.get("checkpoint_fields") or {})
        parser_changed = bool(cp) and cp.get("parser_version", 1) < adapter.cursor_version
        refreshing = parser_changed or bool(cp.get("parser_refresh", False))

        can_skip_fn = getattr(adapter, "can_skip_unchanged", None)
        if can_skip_fn is not None:
            unchanged = can_skip_fn(ad_source, session_ref, stat, identity, cp, meta)
        else:
            unchanged = (
                not compressed
                and not refreshing
                and not cp.get("mtime_racy")
                and cp.get("size") == stat.st_size
                and cp.get("mtime") == stat.st_mtime_ns
            )
        if unchanged:
            if meta.get("note_session") or (cp_fields and any(cp.get(k) != v for k, v in cp_fields.items())):
                with self.store.transaction():
                    self._persist_session_lineage(source.tool, session_ref, meta)
                    if cp_fields:
                        self.store.save_checkpoint(key, {**cp, **cp_fields})
            if self._missing_diag_keys is None or key in self._missing_diag_keys:
                self.store.ingest.clear_diagnostic(key, detail="日志文件暂不可用。")
                if self._missing_diag_keys is not None:
                    self._missing_diag_keys.discard(key)
            return None

        if source.project_id:
            if enabled_projects is not None:
                proj_enabled = source.project_id in enabled_projects
            else:
                proj_enabled = any(
                    p["id"] == source.project_id and p["enabled"] for p in self.store.list_projects()
                )
            if not proj_enabled:
                self._diagnostic(source, path, "paused", "project paused or removed", key=key)
                return None

        if not session_ref.native_session_id:
            session_ref = replace(session_ref, native_session_id=self.fallback_session(path))

        is_snapshot = bool(getattr(adapter, "is_snapshot_path", lambda _p: False)(path))
        if path.suffix == ".txt" and not is_snapshot:
            raise ValueError("text transcripts are supported for snapshot adapters only")

        anchor = cp.get("refresh_anchor") if refreshing else None
        if parser_changed and cp.get("offset", 0):
            anchor = {"offset": cp["offset"], "hash": cp["prefix_hash"]}
        if anchor and not self._refresh_stable(source, key, cp, path, anchor):
            return None

        if is_snapshot and cp:
            with self.store.lock:
                excluded = self.store.db.execute(
                    "SELECT 1 FROM exclusions WHERE session_id=? LIMIT 1",
                    (source.tool + ":" + session_ref.native_session_id,),
                ).fetchone()
            if excluded:
                self._diagnostic(source, path, "quarantined", "text snapshot changed after deletion")
                return None

        legacy_cp = checkpoint_from_legacy_dict(key, source.tool, cp) if cp else None
        if hasattr(adapter, "record_limit"):
            adapter.record_limit = self.record_limit
        read_kwargs = self._read_extra_kwargs(adapter)
        batch = adapter.read(ad_source, session_ref, legacy_cp, **read_kwargs)

        new_cp = checkpoint_to_legacy_dict(batch.candidate_checkpoint)
        rewritten = bool(new_cp.pop("rewritten", False))
        did_parser_change = bool(new_cp.pop("parser_changed", False))
        finished = bool(new_cp.get("finished"))

        if rewritten:
            if quarantine_on_rewrite:
                with self.store.transaction():
                    self.store.save_checkpoint(key, {**cp, "quarantined": True})
                self._diagnostic(
                    source, path, "quarantined",
                    "自定义 JSONL 日志须增量追加，文件改写或替换已隔离。", key=key,
                )
                return None
            sid = cp.get("session", session_ref.native_session_id)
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
                return None
            anchor = None

        if anchor and not self._refresh_stable(source, key, cp, path, anchor):
            return None

        return {
            "source": source,
            "path": path,
            "adapter": adapter,
            "resolved_str": resolved_str,
            "key": key,
            "cp": cp,
            "cp_fields": cp_fields,
            "session_ref": session_ref,
            "meta": meta,
            "stat": stat,
            "compressed": compressed,
            "is_snapshot": is_snapshot,
            "parser_changed": parser_changed,
            "refreshing": refreshing,
            "anchor": anchor,
            "batch": batch,
            "new_cp": new_cp,
            "rewritten": rewritten,
            "did_parser_change": did_parser_change,
            "finished": finished,
            "est_bytes": sum(len(ev.content) for ev in batch.events),
        }

    def _commit_prepared(self, prepared: dict, *, cp_cache=None) -> bool:
        """Stage 2: commit one prepared file inside the caller's active write transaction."""
        source = prepared["source"]
        path = prepared["path"]
        adapter = prepared["adapter"]
        resolved_str = prepared["resolved_str"]
        key = prepared["key"]
        cp = prepared["cp"]
        cp_fields = prepared["cp_fields"]
        session_ref = prepared["session_ref"]
        meta = prepared["meta"]
        stat = prepared["stat"]
        compressed = prepared["compressed"]
        is_snapshot = prepared["is_snapshot"]
        parser_changed = prepared["parser_changed"]
        refreshing = prepared["refreshing"]
        anchor = prepared["anchor"]
        batch = prepared["batch"]
        new_cp = prepared["new_cp"]
        rewritten = prepared["rewritten"]
        did_parser_change = prepared["did_parser_change"]
        finished = prepared["finished"]

        oversized = [(d["offset"], d["context"]) for d in batch.diagnostics if d.get("code") == "oversized_record"]
        malformed = [d["offset"] for d in batch.diagnostics if d.get("code") == "invalid_transcript"]
        uncertain_messages = sum(1 for d in batch.diagnostics if d.get("code") == "uncertain_context")
        unknown_format = [d for d in batch.diagnostics if d.get("code") == "unknown_format"]
        route_oversized_to_malformed = bool(getattr(adapter, "route_oversized_to_malformed", False))
        tracks_malformed_counts = bool(getattr(adapter, "tracks_malformed_counts", False))
        warn_msg_fn = getattr(adapter, "malformed_warning_message", lambda _c="invalid_transcript": "已跳过无法解析的日志记录。")

        ok, reason = self._commit_authorized(source, path)
        if not ok:
            if reason == "paused":
                self._diagnostic(source, path, "paused", "project paused or removed", key=key)
            self._drop_source_backlog(source)
            return False
        self._persist_session_lineage(source.tool, session_ref, meta)
        route_cache = {}
        for ev in batch.events:
            event = Event(
                role=ev.role,
                text=ev.content,
                native_id=ev.native_event_id,
                timestamp=ev.timestamp or "",
                session_id=ev.native_session_id,
                cwd=ev.cwd,
                parent_session_id=ev.parent_session_id,
                kind=ev.kind if ev.kind in ("main", "subagent", "guardian") else "main",
                agent_label=ev.agent_label,
                evidence=dict(ev.evidence),
            )
            self._save(
                source, path, event, ev.source_order, batch.candidate_checkpoint.generation,
                {"session": ev.native_session_id, "cwd": ev.cwd},
                repair_topics=refreshing or (is_snapshot and parser_changed),
                resolved_str=resolved_str, route_cache=route_cache, adapter=adapter,
            )
        if not route_oversized_to_malformed:
            new_cp["skipped"] = self._save_skips(
                source, path, key, cp, oversized, uncertain_messages,
                rewritten or did_parser_change, adapter=adapter,
            )
            if tracks_malformed_counts:
                previous = {} if rewritten else cp.get("malformed", {})
                if malformed:
                    previous = {
                        "count": previous.get("count", 0) + len(malformed),
                        "offsets": [*previous.get("offsets", []), *malformed][-16:],
                    }
                    self._diagnostic(
                        source, path, "warning", warn_msg_fn("invalid_transcript"),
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
            self._diagnostic(
                source, path, "warning", warn_msg_fn(diag_code),
                key=f"malformed:{key}", code=diag_code, skipped_count=len(diag_list),
            )
        if cp_fields:
            new_cp.update(cp_fields)
        if not compressed and finished:
            new_cp.update(size=stat.st_size, mtime=stat.st_mtime_ns)
            if abs(time.time_ns() - stat.st_mtime_ns) < RACY_MTIME_WINDOW_NS:
                new_cp["mtime_racy"] = True
            else:
                new_cp.pop("mtime_racy", None)
        self.store.save_checkpoint(key, new_cp)
        caught_up_fn = getattr(adapter, "caught_up_detail", lambda _p: "")
        detail = caught_up_fn(path)
        if detail:
            self._diagnostic(source, path, "caught_up", detail)
        else:
            self._diagnostic(
                source, path,
                "caught_up" if finished else "backfilling" if batch.has_more else "pending",
                "" if finished else "waiting for complete records or next batch",
                key=key,
            )
        if cp_cache is not None:
            cp_cache[key] = new_cp
        return bool(batch.has_more)

    def _flush_prepared_batch(self, prepared_batch: list[dict], *, cp_cache=None) -> bool:
        """Commit one or more prepared files in a single outer transaction with per-file SAVEPOINT isolation."""
        if not prepared_batch:
            return False
        if len(prepared_batch) == 1:
            item = prepared_batch[0]
            try:
                with self.store.transaction():
                    return self._commit_prepared(item, cp_cache=cp_cache)
            except Exception as exc:
                if self.stop.is_set() and isinstance(exc, InterruptedError):
                    return False
                self._diagnostic(item["source"], item["path"], "error", f"{type(exc).__name__}: {exc}")
                return False
        more = False
        failed_diags: list[tuple] = []
        with self.store.transaction():
            for idx in range(len(prepared_batch)):
                if self.stop.is_set():
                    break
                item = prepared_batch[idx]
                prepared_batch[idx] = None
                pending_mark = len(self.store.database._pending_fts)
                self.store.db.execute("SAVEPOINT p6_file")
                try:
                    more = self._commit_prepared(item, cp_cache=cp_cache) or more
                    self.store.db.execute("RELEASE SAVEPOINT p6_file")
                except Exception as exc:
                    if self.stop.is_set() and isinstance(exc, InterruptedError):
                        raise
                    self.store.db.execute("ROLLBACK TO SAVEPOINT p6_file")
                    self.store.db.execute("RELEASE SAVEPOINT p6_file")
                    self.store.database.truncate_pending_fts(pending_mark)
                    self.store.database._local_device_registered = False
                    self.store.topics._matcher_cache.clear()
                    self.store.clear_tx_cache()
                    failed_diags.append((item["source"], item["path"], exc))
        for source, path, exc in failed_diags:
            self._diagnostic(source, path, "error", f"{type(exc).__name__}: {exc}")
        return more

    def _sync(self, source, path, *, cp_cache=None):
        """Unified capture sync path routing every registered agent through CaptureAdapter."""
        prepared = self._prepare_sync(source, path, cp_cache=cp_cache)
        if prepared is None:
            return False
        with self.store.transaction():
            return self._commit_prepared(prepared, cp_cache=cp_cache)

    def _refresh_stable(self, source, key, checkpoint, path, anchor):
        if prefix_hash(path, anchor["offset"], self.stop) == anchor["hash"]:
            return True
        with self.store.transaction():
            self.store.save_checkpoint(key, {**checkpoint, "quarantined": True})
        self._diagnostic(source, path, "quarantined", "source changed during parser refresh; inspect before replay")
        return False

    def _save_skips(self, source, path, key, checkpoint, oversized, uncertain_messages, reset, *, adapter=None):
        previous = checkpoint.get("skipped", {})
        skipped = {} if reset else dict(previous)
        if reset:
            for project_id in previous:
                self.store.ingest.clear_diagnostic(f"oversized:{key}:{project_id}")
        changed = set()
        for position, context in oversized:
            project_id = self._skip_project(source, context, path, adapter=adapter) or ""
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

    def _skip_project(self, source, context, path=None, *, adapter=None):
        if not (context["session_known"] and context["cwd_known"]):
            return None
        if not self._valid_source_cwd(source, context["cwd"], adapter=adapter):
            return None
        project_id, _, _ = route(self.store, source, context, path)
        return project_id if self._project_allowed(source, project_id) else None

    @staticmethod
    def _project_allowed(source, project_id):
        allowed = (
            (source.project_filter,) if isinstance(source.project_filter, str)
            else source.project_filter
        )
        return allowed is None or project_id in allowed

    @staticmethod
    def _valid_source_cwd(source, cwd, *, adapter=None):
        if source.custom_spec:
            return source.custom_spec["source"]["routing"] != "cwd" or (
                isinstance(cwd, str) and absolute_cwd(cwd)
            )
        if source.authorized_root and bool(getattr(adapter, "requires_cwd_for_shared_root", True)):
            return isinstance(cwd, str) and absolute_cwd(cwd)
        return True

    def _save(
        self, source, path, event, position, generation, context,
        repair_topics=False, resolved_str=None, route_cache=None, *, adapter=None,
    ):
        cwd = event.cwd if source.custom_spec else event.cwd or context.get("cwd")
        if not self._valid_source_cwd(source, cwd, adapter=adapter):
            return
        cache_key = (cwd, context.get("session"))
        if route_cache is not None and cache_key in route_cache:
            pid, binding, valid = route_cache[cache_key]
        else:
            pid, binding, valid = route(self.store, source, dict(context, cwd=cwd), path)
            if route_cache is not None:
                route_cache[cache_key] = (pid, binding, valid)
        if binding and not self._project_allowed(source, pid):
            raise ValueError("managed session outside source scope")
        if not valid or not self._project_allowed(source, pid):
            return
        path_str = resolved_str if resolved_str is not None else str(path.resolve())
        native = (
            event.native_id
            if event.native_id and event.native_id not in (":call", ":output")
            else f"source:{path_str}:v{generation}:{position}"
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
            if event.parent_session_id or event.kind != "main" or event.agent_label:
                self.store.note_session(
                    source.tool,
                    context["session"],
                    kind=event.kind,
                    parent_session=event.parent_session_id,
                    agent_label=event.agent_label,
                )
            if binding:
                link_source_event(self.store, binding, native, mid)
            if repair_topics:
                self.store.discard_cursor_wrapper_topics(pid, mid)
            self.store.assign_topic(
                pid, mid, role=event.role, text=event.text, session_id=f"{source.tool}:{context['session']}"
            )

    async def _scan(self):
        async with self._scan_lock:
            while not self.stop.is_set():
                more = await asyncio.to_thread(self.scan_once)
                if not more or self.stop.is_set():
                    break
                await asyncio.sleep(0)

    async def run(self):
        roots, watcher = None, None
        changed = self.scan_requested
        on_macos = sys.platform == "darwin"
        base_rescan = (
            float(self.rescan_seconds)
            if self.rescan_seconds is not None
            else (MACOS_RESCAN_SECONDS if on_macos else DEFAULT_HEALTHY_RESCAN_SECONDS)
        )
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
            return tuple(sorted({
                str(Path(p).resolve().parent if Path(p).is_file() else Path(p).resolve())
                for p in paths if Path(p).exists()
            }))

        async def watch(paths, active_globs):
            nonlocal watcher_backoff, watcher_retry_at, watcher_had_error
            try:
                async for changes in awatch(
                    *paths,
                    debounce=self.watch_debounce_ms,
                    step=self.watch_step_ms,
                    force_polling=True if on_macos else None,
                    watch_filter=lambda _change, path: any(fnmatch(Path(path).name, pat) for pat in active_globs),
                ):
                    if watcher_had_error:
                        watcher_had_error = False
                        watcher_backoff = self._watcher_backoff_base
                        await asyncio.to_thread(self.store.ingest.clear_diagnostic, "watcher")
                    await asyncio.to_thread(self.enqueue_changed_paths, [p for _, p in changes])
            except Exception as exc:
                self.store.diagnostic("watcher", "error", str(exc))
                if paths:
                    for root_path in paths:
                        self.scheduler.mark_root_rescan(root_path)
                    self._targeted_ready.set()
                else:
                    changed.set()
                watcher_had_error = True
                watcher_retry_at = asyncio.get_running_loop().time() + watcher_backoff
                watcher_backoff = min(watcher_backoff * 2.0, self._watcher_backoff_max)

        async def _wait_for_wake(timeout_s: float) -> None:
            if timeout_s <= 0 or self.stop.is_set() or self._targeted_ready.is_set() or changed.is_set():
                return
            waiters = [
                asyncio.create_task(self.stop.wait()),
                asyncio.create_task(self._targeted_ready.wait()),
                asyncio.create_task(changed.wait()),
            ]
            try:
                await asyncio.wait(waiters, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiter in waiters:
                    if not waiter.done():
                        waiter.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)

        roots = await asyncio.to_thread(current_roots)
        if roots:
            active_globs = await asyncio.to_thread(self._active_watch_globs)
            watcher = asyncio.create_task(watch(roots, active_globs))
            await asyncio.sleep(0)
        await self._scan()
        loop = asyncio.get_running_loop()
        last_scan = loop.time()
        last_root_poll = last_scan
        try:
            while not self.stop.is_set():
                now = loop.time()
                if changed.is_set() or now - last_root_poll >= self.root_poll_seconds:
                    last_root_poll = now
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
                        if roots:
                            active_globs = await asyncio.to_thread(self._active_watch_globs)
                            watcher = asyncio.create_task(watch(roots, active_globs))
                        else:
                            watcher = None
                        changed.set()
                if roots and (watcher is None or watcher.done()) and not self.stop.is_set():
                    if now >= watcher_retry_at:
                        active_globs = await asyncio.to_thread(self._active_watch_globs)
                        watcher = asyncio.create_task(watch(roots, active_globs))
                        await asyncio.sleep(0)
                        for root_path in roots:
                            self.scheduler.mark_root_rescan(root_path)
                        self._targeted_ready.set()
                if self._targeted_ready.is_set():
                    self._targeted_ready.clear()
                    async with self._scan_lock:
                        outcome = await asyncio.to_thread(self.sync_targeted)
                    if outcome.get("more"):
                        self._targeted_ready.set()
                    if outcome.get("recovered"):
                        last_scan = loop.time()
                active_rescan = min(base_rescan, DEGRADED_RESCAN_SECONDS) if watcher_had_error else base_rescan
                if changed.is_set() or loop.time() - last_scan >= active_rescan:
                    changed.clear()
                    await self._scan()
                    last_scan = loop.time()
                now = loop.time()
                wait_s = min(
                    max(0.0, (last_scan + active_rescan) - now),
                    max(0.0, (last_root_poll + self.root_poll_seconds) - now),
                )
                if roots and (watcher is None or watcher.done()) and watcher_retry_at > now:
                    wait_s = min(wait_s, max(0.02, watcher_retry_at - now))
                await _wait_for_wake(wait_s)
        finally:
            self.stop.set()
            if watcher:
                watcher.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher
