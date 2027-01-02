"""Calibrated non-blocking benchmark harness for Memory Hub v0.8.2 P1.

Measures separated scenarios on synthetic multi-scale, dual-profile corpora:
1. Cold import (wall, CPU, I/O, RSS, DB/WAL).
2. Warm idempotent rescan (wall, CPU, files enumerated).
3. Pure search (cold / warmed / repeated across low-freq, high-freq, mixed 50q, filtered+paged)
   plus EXPLAIN QUERY PLAN and staged SQL / Python scoring / body fetch / excerpt decomposition.
4. Pure idle soak starting AFTER ``startup_scan_done`` and watcher armed.
5. Live watcher E2E append probes with staged timing breakdown (async independent reader).
6. Concurrent read/write load with lock wait/hold stats.
7. Multi-source simultaneous burst covering EVERY source in Alpha AND Beta (zero-drop timeouts).
8. Fault recovery (truncated half-line JSONL followed by completion).
9. Streaming per-record integrity verification across all initial + live messages.
"""

from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from datetime import datetime, timezone
import importlib.util
import json
import math
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import statistics
import subprocess
import sys
import time

import psutil

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

# Enable lock wait/hold timing before constructing HubStore instances.
os.environ.setdefault("MEMORY_HUB_LOCK_TIMING", "1")

from memory_hub.ingestion.collector import Collector  # noqa: E402
from memory_hub.retrieval.text import (  # noqa: E402
    and_expression,
    blend_scores,
    content_terms,
    event_time,
    expression,
    query_terms,
)
from memory_hub.storage.store import HubStore  # noqa: E402


def _load_corpus_module():
    path = Path(__file__).with_name("v082_p1_corpus.py")
    spec = importlib.util.spec_from_file_location("v082_p1_corpus", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load corpus module: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def pct_summary(
    values: list[float],
    *,
    timeouts: int = 0,
    errors: int = 0,
) -> dict:
    """Nearest-rank percentile summary with explicit sample-adequacy flags."""
    n = len(values)
    if n == 0:
        return {
            "n": 0,
            "min": 0.0,
            "median": 0.0,
            "p50": 0.0,
            "p95": 0.0,
            "p99": 0.0,
            "max": 0.0,
            "p95_observation_only": True,
            "p99_observation_only": True,
            "timeouts": timeouts,
            "errors": errors,
        }
    ordered = sorted(values)

    def _at(q: float) -> float:
        idx = min(n - 1, max(0, math.ceil(q * n) - 1))
        return round(ordered[idx], 3)

    return {
        "n": n,
        "min": round(ordered[0], 3),
        "median": round(statistics.median(ordered), 3),
        "p50": _at(0.5),
        "p95": _at(0.95),
        "p99": _at(0.99),
        "max": round(ordered[-1], 3),
        "p95_observation_only": n < 20,
        "p99_observation_only": n < 100,
        "timeouts": timeouts,
        "errors": errors,
    }


def _io_snapshot(proc: psutil.Process) -> tuple[int, int]:
    try:
        io = proc.io_counters()
        return int(io.read_bytes), int(io.write_bytes)
    except Exception:
        return 0, 0


def _cpu_seconds(proc: psutil.Process) -> float:
    t = proc.cpu_times()
    return float(t.user + t.system)


def _file_size_mib(path: Path) -> float:
    try:
        return round(path.stat().st_size / (1024 * 1024), 3)
    except OSError:
        return 0.0


def _git_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT, text=True, timeout=5
        ).strip()
    except Exception:
        return "unknown"


def _lock_stats(store: HubStore) -> dict:
    samples = list(getattr(store.lock, "samples", ()))
    if not samples:
        return {"enabled": False, "samples": 0, "wait_ms": pct_summary([]), "hold_ms": pct_summary([])}
    waits = [item[1] * 1000.0 for item in samples]
    holds = [item[2] * 1000.0 for item in samples]
    return {
        "enabled": True,
        "samples": len(samples),
        "wait_ms": pct_summary(waits),
        "hold_ms": pct_summary(holds),
    }


def _reset_lock_samples(store: HubStore) -> None:
    if hasattr(store.lock, "samples"):
        store.lock.samples.clear()


class SearchReaderWorker:
    """Dedicated single-thread read worker owning an independent HubStore connection."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="p1-reader")
        self._store: HubStore | None = None

    def _ensure_store(self) -> HubStore:
        if self._store is None:
            self._store = HubStore(self.db_path)
        return self._store

    def reset_connection(self) -> None:
        def _reset():
            if self._store is not None:
                self._store.close()
                self._store = None

        self._executor.submit(_reset).result()

    def clear_cache(self) -> None:
        def _clear():
            st = self._ensure_store()
            st._search_cache = None

        self._executor.submit(_clear).result()

    def search_sync(self, project_id: str, query: str, **kwargs) -> dict:
        def _run():
            st = self._ensure_store()
            return st.search_context(project_id, query, **kwargs)

        return self._executor.submit(_run).result()

    async def search_async(self, project_id: str, query: str, **kwargs) -> dict:
        loop = asyncio.get_running_loop()

        def _run():
            st = self._ensure_store()
            return st.search_context(project_id, query, **kwargs)

        return await loop.run_in_executor(self._executor, _run)

    def submit_fn(self, fn):
        return asyncio.get_running_loop().run_in_executor(self._executor, fn)

    def explain_and_decompose_search(self, project_id: str, query: str, *, limit: int = 10) -> dict:
        """Capture EXPLAIN QUERY PLAN, candidate counts, and staged latency decomposition."""

        def _run():
            st = self._ensure_store()
            st._search_cache = None
            t_total0 = time.perf_counter()
            and_expr = and_expression(query)
            or_expr = expression(query)
            expr = and_expr or or_expr
            terms = content_terms(query) if and_expr else query_terms(query)
            snapshot = int(st.db.execute("SELECT coalesce(max(seq),0) FROM messages").fetchone()[0])

            sql = (
                "WITH hit AS MATERIALIZED ("
                "SELECT message_id, bm25(message_fts) AS relevance FROM message_fts WHERE message_fts MATCH ?) "
                "SELECT m.id AS id, m.seq AS seq, m.timestamp, m.collected_at, min(hit.relevance) AS relevance "
                "FROM hit CROSS JOIN messages m ON m.id=hit.message_id "
                "JOIN sessions s ON s.id=m.session_id "
                "WHERE m.project_id=? AND m.seq<=? GROUP BY m.id"
            )
            plan_rows = st.db.execute("EXPLAIN QUERY PLAN " + sql, [expr, project_id, snapshot]).fetchall()
            plan = [r[3] for r in plan_rows]

            raw_fts_hits = int(
                st.db.execute("SELECT count(*) FROM message_fts WHERE message_fts MATCH ?", [expr]).fetchone()[0]
            )

            t_sql0 = time.perf_counter()
            rows = st.db.execute(sql, [expr, project_id, snapshot]).fetchall()
            sql_ms = (time.perf_counter() - t_sql0) * 1000.0

            t_score0 = time.perf_counter()
            ranked = blend_scores(
                {
                    "id": row["id"],
                    "seq": row["seq"],
                    "event_time": event_time(row["timestamp"], row["collected_at"]),
                    "rank": row["relevance"],
                }
                for row in rows
            )
            python_score_ms = (time.perf_counter() - t_score0) * 1000.0

            window = ranked[:limit]
            t_body0 = time.perf_counter()
            found = {}
            if window:
                slots = ",".join("?" for _ in window)
                found = {
                    r["id"]: r
                    for r in st.db.execute(
                        "SELECT * FROM messages WHERE id IN (" + slots + ")", [h["id"] for h in window]
                    )
                }
            ordered_rows = [found[h["id"]] for h in window if h["id"] in found]
            body_fetch_ms = (time.perf_counter() - t_body0) * 1000.0

            t_page0 = time.perf_counter()
            page = st.search.page(ordered_rows, expr, terms, limit, 12000)
            page_excerpt_ms = (time.perf_counter() - t_page0) * 1000.0

            total_ms = (time.perf_counter() - t_total0) * 1000.0
            summed = sql_ms + python_score_ms + body_fetch_ms + page_excerpt_ms
            unattributed_ms = max(0.0, total_ms - summed)
            return {
                "query": query,
                "expr": expr,
                "raw_fts_hits": raw_fts_hits,
                "filtered_candidates": len(rows),
                "returned_items": len(page.get("items", ())),
                "explain_query_plan": plan,
                "sql_ms": round(sql_ms, 3),
                "python_score_ms": round(python_score_ms, 3),
                "body_fetch_ms": round(body_fetch_ms, 3),
                "page_excerpt_ms": round(page_excerpt_ms, 3),
                "total_ms": round(total_ms, 3),
                "unattributed_ms": round(unattributed_ms, 3),
            }

        return self._executor.submit(_run).result()

    def close(self) -> None:
        def _close():
            if self._store is not None:
                self._store.close()
                self._store = None

        try:
            self._executor.submit(_close).result(timeout=10)
        finally:
            self._executor.shutdown(wait=True)


class _CalibratedCollector(Collector):
    """Observed Collector signaling startup scan completion and per-path stage timestamps."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.startup_scan_done = asyncio.Event()
        self.iter_logs_calls = 0
        self.files_enumerated = 0
        self.queue_depth_max = 0
        self._startup_marked = False
        self.path_timings: dict[str, dict[str, float]] = {}
        self._norm_cache: dict[str, str] = {}

    def reset_counters(self) -> None:
        self.iter_logs_calls = 0
        self.files_enumerated = 0
        self.queue_depth_max = 0
        self.path_timings.clear()

    def _norm(self, path: str | Path) -> str:
        raw = str(path)
        cached = self._norm_cache.get(raw)
        if cached is not None:
            return cached
        resolved = str(Path(path).resolve())
        self._norm_cache[raw] = resolved
        return resolved

    async def _scan(self):
        await super()._scan()
        if not self._startup_marked:
            self._startup_marked = True
            self.startup_scan_done.set()

    def _iter_logs(self, source, root, archive):
        self.iter_logs_calls += 1
        for path in super()._iter_logs(source, root, archive):
            self.files_enumerated += 1
            yield path

    def enqueue_changed_paths(self, changed_paths):
        now = time.perf_counter()
        for raw in changed_paths:
            key = self._norm(raw)
            rec = self.path_timings.setdefault(key, {})
            rec.setdefault("notified_t", now)
        res = super().enqueue_changed_paths(changed_paths)
        done = time.perf_counter()
        for raw in changed_paths:
            key = self._norm(raw)
            self.path_timings.setdefault(key, {}).setdefault("enqueued_t", done)
        pending = int(self.scheduler.stats().get("total_queued", 0))
        if pending > self.queue_depth_max:
            self.queue_depth_max = pending
        return res

    def _sync(self, source, path, *, cp_cache=None):
        if not self.path_timings:
            return super()._sync(source, path, cp_cache=cp_cache)
        key = self._norm(path)
        rec = self.path_timings.get(key)
        if rec is None:
            return super()._sync(source, path, cp_cache=cp_cache)
        t0 = time.perf_counter()
        res = super()._sync(source, path, cp_cache=cp_cache)
        t1 = time.perf_counter()
        rec.setdefault("sync_start_t", t0)
        rec["commit_done_t"] = t1
        return res


def _run_pure_search(reader: SearchReaderWorker, alpha_pid: str) -> dict:
    low_queries = [f"probe_{i * 7}" for i in range(10)]
    high_queries = [
        "定向增量调度验证",
        "检查点事务幂等",
        "结构化交接漂移检测",
        "跨代理会话溯源",
        "语义暗色模式令牌",
        "TargetedScheduler",
        "StructuredHandoff",
        "content_version",
        "mcp_config_json",
        "pre_v23_backup",
    ]

    # Cold query on fresh connection
    reader.reset_connection()
    t0 = time.perf_counter()
    _ = reader.search_sync(alpha_pid, "TargetedScheduler", limit=10)
    cold_high_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    reader.reset_connection()
    t0 = time.perf_counter()
    _ = reader.search_sync(alpha_pid, "probe_14", limit=10)
    cold_low_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    # Warmed distinct queries (cache cleared before each so we measure real FTS work)
    low_samples: list[float] = []
    for q in low_queries:
        reader.clear_cache()
        tq = time.perf_counter()
        _ = reader.search_sync(alpha_pid, q, limit=10)
        low_samples.append((time.perf_counter() - tq) * 1000.0)

    high_samples: list[float] = []
    for i in range(20):
        reader.clear_cache()
        q = high_queries[i % len(high_queries)]
        tq = time.perf_counter()
        _ = reader.search_sync(alpha_pid, q, limit=10)
        high_samples.append((time.perf_counter() - tq) * 1000.0)

    mixed_samples: list[float] = []
    for i in range(50):
        reader.clear_cache()
        q = high_queries[i % len(high_queries)] if i < 40 else low_queries[i - 40]
        tq = time.perf_counter()
        _ = reader.search_sync(alpha_pid, q, limit=10)
        mixed_samples.append((time.perf_counter() - tq) * 1000.0)

    # Repeated query (cache hit)
    reader.clear_cache()
    _ = reader.search_sync(alpha_pid, "TargetedScheduler", limit=10)
    repeat_samples: list[float] = []
    for _ in range(10):
        tq = time.perf_counter()
        _ = reader.search_sync(alpha_pid, "TargetedScheduler", limit=10)
        repeat_samples.append((time.perf_counter() - tq) * 1000.0)

    # Filtered + 3-page cursor walk asserting zero duplicate IDs across pages
    reader.clear_cache()
    seen_ids: set[str] = set()
    dup_pages = 0
    cursor = None
    pages_walked = 0
    t_fp0 = time.perf_counter()
    for _ in range(3):
        page = reader.search_sync(
            alpha_pid,
            "TargetedScheduler",
            roles=["user"],
            include_archived=False,
            limit=5,
            cursor=cursor,
        )
        pages_walked += 1
        for item in page.get("items", ()):
            if item["id"] in seen_ids:
                dup_pages += 1
            seen_ids.add(item["id"])
        cursor = page.get("next_cursor")
        if not cursor:
            break
    filtered_paged_ms = round((time.perf_counter() - t_fp0) * 1000.0, 3)

    return {
        "cold_low_ms": cold_low_ms,
        "cold_high_ms": cold_high_ms,
        "low_freq_ms": pct_summary(low_samples),
        "high_freq_ms": pct_summary(high_samples),
        "mixed_50q_ms": pct_summary(mixed_samples),
        "repeated_cache_hit_ms": pct_summary(repeat_samples),
        "filtered_and_paged": {
            "total_ms": filtered_paged_ms,
            "pages_walked": pages_walked,
            "unique_items": len(seen_ids),
            "duplicate_ids_across_pages": dup_pages,
        },
        "decomposition_low": reader.explain_and_decompose_search(alpha_pid, "probe_14"),
        "decomposition_high": reader.explain_and_decompose_search(alpha_pid, "TargetedScheduler"),
    }


async def _run_burst_scenario(
    reader: SearchReaderWorker,
    manifest: dict,
    project_ids: dict[str, str],
    append_fn,
    *,
    burst_timeout: float,
    tag: str,
    extra_expected: list[dict],
) -> dict:
    """Append 1 marker to EVERY source (Alpha & Beta) and poll ALL sources concurrently."""
    targets = manifest["probe_targets"]
    meta_by_idx = {s["source_idx"]: s for s in manifest["sources"]}
    entries: list[dict] = []
    burst_t0 = time.perf_counter()

    for target in targets:
        s_idx = target["source_idx"]
        marker = f"p1b{tag}s{s_idx}"
        idx = target["next_msg_idx"]
        target["next_msg_idx"] += 1
        rec = append_fn(
            meta_by_idx[s_idx], target["path"], target["session_id"], target["cwd"], idx, marker
        )
        extra_expected.append(rec)
        entries.append(
            {
                "source_idx": s_idx,
                "tool": target["tool"],
                "project_key": target["project_key"],
                "project_id": project_ids[target["project_key"]],
                "marker": marker,
                "write_t": burst_t0,
            }
        )

    async def _poll_one(entry: dict) -> dict:
        deadline = time.monotonic() + burst_timeout
        error_msg = ""
        while time.monotonic() < deadline:
            try:
                res = await reader.search_async(entry["project_id"], entry["marker"], limit=5)
                if any(entry["marker"] in item.get("text", "") for item in res.get("items", ())):
                    elapsed = round((time.perf_counter() - entry["write_t"]) * 1000.0, 3)
                    return {
                        "source_idx": entry["source_idx"],
                        "tool": entry["tool"],
                        "project_key": entry["project_key"],
                        "visible": True,
                        "elapsed_ms": elapsed,
                        "timed_out": False,
                        "error": "",
                    }
            except Exception as exc:
                error_msg = f"{type(exc).__name__}: {exc}"
            await asyncio.sleep(0.05)
        return {
            "source_idx": entry["source_idx"],
            "tool": entry["tool"],
            "project_key": entry["project_key"],
            "visible": False,
            "elapsed_ms": round((time.perf_counter() - entry["write_t"]) * 1000.0, 3),
            "timed_out": True,
            "error": error_msg,
        }

    per_source = await asyncio.gather(*(_poll_one(e) for e in entries))
    total_ms = round((time.perf_counter() - burst_t0) * 1000.0, 3)
    visible_ms = [r["elapsed_ms"] for r in per_source if r["visible"]]
    timeouts = sum(1 for r in per_source if r["timed_out"])
    errors = sum(1 for r in per_source if r["error"])
    return {
        "sources_total": len(per_source),
        "all_sources_visible": timeouts == 0 and len(visible_ms) == len(per_source),
        "total_elapsed_ms": total_ms,
        "per_source_latency_ms": pct_summary(visible_ms, timeouts=timeouts, errors=errors),
        "per_source": sorted(per_source, key=lambda r: r["source_idx"]),
    }


async def _run_live_scenarios(
    store: HubStore,
    col: _CalibratedCollector,
    reader: SearchReaderWorker,
    manifest: dict,
    project_ids: dict[str, str],
    append_fn,
    *,
    idle_seconds: float,
    idle_interval: float,
    append_probes: int,
    append_timeout: float,
    burst_timeout: float,
    extra_expected: list[dict],
) -> dict:
    proc = psutil.Process(os.getpid())
    alpha_pid = project_ids["alpha"]
    meta_by_idx = {s["source_idx"]: s for s in manifest["sources"]}

    task = asyncio.create_task(col.run())
    # Wait explicitly for startup scan completion instead of arbitrary fixed sleep.
    await asyncio.wait_for(col.startup_scan_done.wait(), timeout=60.0)
    await asyncio.sleep(0.2)
    startup_scan_done_observed = col.startup_scan_done.is_set()

    # 1. Pure idle soak
    col.reset_counters()
    _reset_lock_samples(store)
    cpu_start = _cpu_seconds(proc)
    io_r0, io_w0 = _io_snapshot(proc)
    rss_start = proc.memory_info().rss / (1024 * 1024)
    idle_cpu_samples: list[float] = []
    idle_rss_samples: list[float] = []
    idle_threads: list[int] = []
    idle_handles: list[int] = []
    soak_t0 = time.monotonic()
    prev_t = soak_t0
    prev_cpu = cpu_start
    fixed_5min_window = None
    while time.monotonic() - soak_t0 < idle_seconds:
        step = min(idle_interval, max(0.05, idle_seconds - (time.monotonic() - soak_t0)))
        await asyncio.sleep(step)
        cur_t = time.monotonic()
        cur_cpu = _cpu_seconds(proc)
        dt = max(1e-6, cur_t - prev_t)
        idle_cpu_samples.append(round(((cur_cpu - prev_cpu) / dt) * 100.0, 3))
        if fixed_5min_window is None and (cur_t - soak_t0) >= 300.0:
            elapsed_5m = cur_t - soak_t0
            fixed_5min_window = {
                "seconds": round(elapsed_5m, 3),
                "cpu_pct_mean_single_core": round(((cur_cpu - cpu_start) / elapsed_5m) * 100.0, 3),
                "iter_logs_calls": col.iter_logs_calls,
                "files_enumerated": col.files_enumerated,
            }
        prev_t, prev_cpu = cur_t, cur_cpu
        idle_rss_samples.append(round(proc.memory_info().rss / (1024 * 1024), 2))
        idle_threads.append(proc.num_threads())
        if hasattr(proc, "num_handles"):
            idle_handles.append(proc.num_handles())
    soak_wall = max(1e-6, time.monotonic() - soak_t0)
    cpu_end = _cpu_seconds(proc)
    io_r1, io_w1 = _io_snapshot(proc)
    rss_end = proc.memory_info().rss / (1024 * 1024)
    idle_report = {
        "startup_scan_done_before_sampling": startup_scan_done_observed,
        "seconds": round(soak_wall, 3),
        "samples": len(idle_cpu_samples),
        "cpu_pct_mean_single_core": round(((cpu_end - cpu_start) / soak_wall) * 100.0, 3),
        "cpu_pct_max_sample_single_core": max(idle_cpu_samples) if idle_cpu_samples else 0.0,
        "fixed_5min_window": fixed_5min_window,
        "rss_start_mib": round(rss_start, 2),
        "rss_end_mib": round(rss_end, 2),
        "rss_delta_mib": round(rss_end - rss_start, 2),
        "rss_peak_mib": max(idle_rss_samples) if idle_rss_samples else round(rss_end, 2),
        "threads_min_max": [min(idle_threads), max(idle_threads)] if idle_threads else [],
        "handles_min_max": [min(idle_handles), max(idle_handles)] if idle_handles else [],
        "io_read_bytes_delta": io_r1 - io_r0,
        "io_write_bytes_delta": io_w1 - io_w0,
        "iter_logs_calls": col.iter_logs_calls,
        "files_enumerated": col.files_enumerated,
        "queue_depth_max": col.queue_depth_max,
        "lock": _lock_stats(store),
    }

    # 2. Live watcher E2E append probes with staged timing breakdown
    col.reset_counters()
    primary = manifest["probe_targets"][0]
    primary_meta = meta_by_idx[primary["source_idx"]]
    norm_primary = str(Path(primary["path"]).resolve())
    e2e_ms: list[float] = []
    stage_w2n: list[float] = []
    stage_n2e: list[float] = []
    stage_e2c: list[float] = []
    stage_c2v: list[float] = []
    stage_unattr: list[float] = []
    append_timeouts = 0
    append_errors = 0
    append_details: list[dict] = []
    tag = str(int(time.time()))

    for i in range(append_probes):
        marker = f"p1l{tag}p{i}"
        idx = primary["next_msg_idx"]
        primary["next_msg_idx"] += 1
        col.path_timings.pop(norm_primary, None)
        t_write = time.perf_counter()
        rec = append_fn(primary_meta, primary["path"], primary["session_id"], primary["cwd"], idx, marker)
        extra_expected.append(rec)
        deadline = time.monotonic() + append_timeout
        found = False
        err = ""
        api_ms = 0.0
        while time.monotonic() < deadline:
            try:
                t_api0 = time.perf_counter()
                res = await reader.search_async(project_ids[primary["project_key"]], marker, limit=5)
                api_ms = (time.perf_counter() - t_api0) * 1000.0
                if any(marker in item.get("text", "") for item in res.get("items", ())):
                    found = True
                    break
            except Exception as exc:
                err = f"{type(exc).__name__}: {exc}"
                append_errors += 1
            await asyncio.sleep(0.05)
        t_visible = time.perf_counter()
        total_ms = round((t_visible - t_write) * 1000.0, 3)
        if not found:
            append_timeouts += 1
            append_details.append({"probe": i, "visible": False, "timed_out": True, "elapsed_ms": total_ms, "error": err})
            continue
        e2e_ms.append(total_ms)
        pt = col.path_timings.get(norm_primary, {})
        w2n = max(0.0, (pt["notified_t"] - t_write) * 1000.0) if "notified_t" in pt else 0.0
        n2e = (
            max(0.0, (pt["enqueued_t"] - pt["notified_t"]) * 1000.0)
            if "notified_t" in pt and "enqueued_t" in pt
            else 0.0
        )
        e2c = (
            max(0.0, (pt["commit_done_t"] - pt["enqueued_t"]) * 1000.0)
            if "enqueued_t" in pt and "commit_done_t" in pt
            else 0.0
        )
        c2v = max(0.0, (t_visible - pt["commit_done_t"]) * 1000.0) if "commit_done_t" in pt else 0.0
        unattr = max(0.0, total_ms - (w2n + n2e + e2c + c2v))
        stage_w2n.append(w2n)
        stage_n2e.append(n2e)
        stage_e2c.append(e2c)
        stage_c2v.append(c2v)
        stage_unattr.append(unattr)
        append_details.append(
            {
                "probe": i,
                "visible": True,
                "total_e2e_ms": total_ms,
                "write_to_notify_ms": round(w2n, 3),
                "notify_to_enqueue_ms": round(n2e, 3),
                "enqueue_to_commit_ms": round(e2c, 3),
                "commit_to_fts_visible_ms": round(c2v, 3),
                "api_return_ms": round(api_ms, 3),
                "unattributed_ms": round(unattr, 3),
            }
        )
        await asyncio.sleep(0.05)

    live_append_report = {
        "watcher_wait_included": True,
        "probes_requested": append_probes,
        "probes_found": len(e2e_ms),
        "total_e2e_ms": pct_summary(e2e_ms, timeouts=append_timeouts, errors=append_errors),
        "write_to_notify_ms": pct_summary(stage_w2n),
        "notify_to_enqueue_ms": pct_summary(stage_n2e),
        "enqueue_to_commit_ms": pct_summary(stage_e2c),
        "commit_to_fts_visible_ms": pct_summary(stage_c2v),
        "unattributed_ms": pct_summary(stage_unattr),
        "iter_logs_calls": col.iter_logs_calls,
        "files_enumerated": col.files_enumerated,
        "samples": append_details[:10],
    }

    # 3. Concurrent R/W (async reader queries running concurrently with live appends)
    _reset_lock_samples(store)
    cw_search_ms: list[float] = []
    cw_errors = 0
    cw_markers: list[str] = []

    async def _writer_loop():
        for i in range(max(1, min(5, append_probes))):
            marker = f"p1c{tag}i{i}"
            idx = primary["next_msg_idx"]
            primary["next_msg_idx"] += 1
            rec = append_fn(primary_meta, primary["path"], primary["session_id"], primary["cwd"], idx, marker)
            extra_expected.append(rec)
            cw_markers.append(marker)
            await asyncio.sleep(0.2)

    async def _reader_loop():
        nonlocal cw_errors
        for i in range(5):
            q = "TargetedScheduler" if i % 2 == 0 else "probe_14"
            reader.clear_cache()
            t0 = time.perf_counter()
            try:
                await reader.search_async(alpha_pid, q, limit=10)
                cw_search_ms.append((time.perf_counter() - t0) * 1000.0)
            except Exception:
                cw_errors += 1
            await asyncio.sleep(0.1)

    await asyncio.gather(_writer_loop(), _reader_loop())
    # Drain concurrent writes before starting burst & fault_recovery so phases stay isolated.
    cw_deadline = time.monotonic() + append_timeout
    for m in cw_markers:
        while time.monotonic() < cw_deadline:
            res = await reader.search_async(project_ids[primary["project_key"]], m, limit=5)
            if any(m in item.get("text", "") for item in res.get("items", ())):
                break
            await asyncio.sleep(0.05)
    concurrent_report = {
        "search_during_write_ms": pct_summary(cw_search_ms, errors=cw_errors),
        "lock": _lock_stats(store),
    }

    # 4. Multi-source simultaneous burst covering EVERY source in Alpha AND Beta
    burst_report = await _run_burst_scenario(
        reader,
        manifest,
        project_ids,
        append_fn,
        burst_timeout=burst_timeout,
        tag=tag,
        extra_expected=extra_expected,
    )

    # 5. Fault recovery: truncated half-line -> verify unchanged -> complete line -> verify +1
    async with col._scan_lock:
        fr_marker = f"p1h{tag}"
        fr_idx = primary["next_msg_idx"]
        primary["next_msg_idx"] += 1
        corpus_mod = _load_corpus_module()
        full_line, stored_nid = corpus_mod.format_message_line(
            primary_meta["tool"],
            primary["session_id"],
            primary["cwd"],
            fr_idx,
            "assistant",
            f"live probe {fr_marker}",
            f"live-{primary['session_id']}-{fr_idx}-{fr_marker}",
            120_000 + fr_idx,
        )
        split_at = len(full_line) // 2
        first_half = full_line[:split_at]
        second_half = full_line[split_at:]

        await asyncio.to_thread(col.enqueue_changed_paths, [primary["path"]])
        await asyncio.to_thread(col.sync_targeted)
        count_before = int(store.db.execute("SELECT count(*) FROM messages").fetchone()[0])
        with Path(primary["path"]).open("ab") as fh:
            fh.write(first_half.encode("utf-8"))
        await asyncio.to_thread(col.enqueue_changed_paths, [primary["path"]])
        await asyncio.to_thread(col.sync_targeted)
        count_mid = int(store.db.execute("SELECT count(*) FROM messages").fetchone()[0])

        with Path(primary["path"]).open("ab") as fh:
            fh.write(second_half.encode("utf-8"))
        await asyncio.to_thread(col.enqueue_changed_paths, [primary["path"]])
        await asyncio.to_thread(col.sync_targeted)
        count_after = int(store.db.execute("SELECT count(*) FROM messages").fetchone()[0])
    fr_hits = await reader.search_async(project_ids[primary["project_key"]], fr_marker, limit=5)
    extra_expected.append(
        {
            "session_id": f"{primary_meta['tool']}:{primary['session_id']}",
            "source": str(Path(primary["path"]).resolve()),
            "native_key": stored_nid,
            "project_key": primary["project_key"],
            "text": f"live probe {fr_marker}",
            "order_index": fr_idx,
        }
    )
    fault_recovery_report = {
        "count_before_half_line": count_before,
        "count_after_half_line": count_mid,
        "count_after_completion": count_after,
        "half_line_held_cleanly": count_mid == count_before,
        "completed_line_ingested_once": count_after == count_before + 1,
        "searchable_after_completion": any(fr_marker in item.get("text", "") for item in fr_hits.get("items", ())),
    }

    # 6. Clean shutdown
    shut_t0 = time.perf_counter()
    col.stop.set()
    with suppress(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=15.0)
    shutdown_s = round(time.perf_counter() - shut_t0, 3)

    return {
        "pure_idle": idle_report,
        "live_append": live_append_report,
        "concurrent_rw": concurrent_report,
        "multi_source_burst": burst_report,
        "fault_recovery": fault_recovery_report,
        "shutdown_seconds": shutdown_s,
    }


def run_benchmark(
    work_dir: Path | str,
    *,
    scale: str = "XS",
    profile: str = "codex_only",
    seed: int = 20270102,
    idle_seconds: float = 5.0,
    idle_interval: float = 1.0,
    append_probes: int = 5,
    append_timeout: float = 15.0,
    burst_timeout: float = 30.0,
    sources_override: int | None = None,
    files_override: int | None = None,
    messages_override: int | None = None,
    keep_workdir: bool = False,
) -> dict:
    """Execute the full calibrated P1 benchmark suite and return the structured report."""
    corpus_mod = _load_corpus_module()
    root = Path(work_dir).resolve()
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / "bench.sqlite3"
    proc = psutil.Process(os.getpid())

    try:
        t_gen = time.perf_counter()
        manifest = corpus_mod.generate_corpus(
            root / "corpus",
            scale=scale,
            profile=profile,
            seed=seed,
            sources_override=sources_override,
            files_override=files_override,
            messages_override=messages_override,
        )
        gen_s = round(time.perf_counter() - t_gen, 3)

        extra_expected: list[dict] = []
        with closing(HubStore(db_path)) as store:
            project_ids = {
                key: store.create_project(key, [path]) for key, path in manifest["projects"].items()
            }
            sources = corpus_mod.build_sources(manifest, project_ids, store=store)
            col = _CalibratedCollector(store, sources)

            # 1. Cold import
            _reset_lock_samples(store)
            rss_before = proc.memory_info().rss / (1024 * 1024)
            cpu0 = _cpu_seconds(proc)
            io_r0, io_w0 = _io_snapshot(proc)
            t_cold = time.perf_counter()
            while col.scan_once():
                pass
            cold_wall = max(1e-6, time.perf_counter() - t_cold)
            cpu1 = _cpu_seconds(proc)
            io_r1, io_w1 = _io_snapshot(proc)
            rss_after = proc.memory_info().rss / (1024 * 1024)
            db_count = int(store.db.execute("SELECT count(*) FROM messages").fetchone()[0])
            cold_report = {
                "seconds": round(cold_wall, 3),
                "cpu_seconds": round(cpu1 - cpu0, 3),
                "cpu_pct_single_core": round(((cpu1 - cpu0) / cold_wall) * 100.0, 2),
                "msgs_per_sec": round(db_count / cold_wall, 1),
                "db_messages": db_count,
                "expected_messages": manifest["expected_total"],
                "exact_count_match": db_count == manifest["expected_total"],
                "rss_before_mib": round(rss_before, 2),
                "rss_after_mib": round(rss_after, 2),
                "io_read_bytes_delta": io_r1 - io_r0,
                "io_write_bytes_delta": io_w1 - io_w0,
                "db_size_mib": _file_size_mib(db_path),
                "wal_size_mib": _file_size_mib(Path(str(db_path) + "-wal")),
                "lock": _lock_stats(store),
            }

            # 2. Warm idempotent rescan
            col.reset_counters()
            cpu0 = _cpu_seconds(proc)
            t_warm = time.perf_counter()
            col.scan_once()
            warm_wall = time.perf_counter() - t_warm
            cpu1 = _cpu_seconds(proc)
            after_warm = int(store.db.execute("SELECT count(*) FROM messages").fetchone()[0])
            warm_report = {
                "seconds": round(warm_wall, 4),
                "cpu_seconds": round(cpu1 - cpu0, 4),
                "iter_logs_calls": col.iter_logs_calls,
                "files_enumerated": col.files_enumerated,
                "delta_messages": after_warm - db_count,
                "idempotent": after_warm == db_count,
            }

            reader = SearchReaderWorker(db_path)
            try:
                # 3. Pure search on independent connection
                pure_search_report = _run_pure_search(reader, project_ids["alpha"])

                # 4–8. Live phases
                live_report = asyncio.run(
                    _run_live_scenarios(
                        store,
                        col,
                        reader,
                        manifest,
                        project_ids,
                        corpus_mod.append_live_message,
                        idle_seconds=idle_seconds,
                        idle_interval=idle_interval,
                        append_probes=append_probes,
                        append_timeout=append_timeout,
                        burst_timeout=burst_timeout,
                        extra_expected=extra_expected,
                    )
                )
            finally:
                reader.close()

        # 9. Full streaming per-record integrity verification
        integrity = corpus_mod.verify_corpus_integrity(
            db_path, manifest, project_ids, extra_expected=extra_expected
        )

        return {
            "suite": "memory-hub-v0.8.2-p1-calibrated",
            "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "git_sha": _git_sha(),
            "os": platform.platform(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "statistics_contract": {
                "percentile_algorithm": "nearest-rank: idx = min(n - 1, max(0, ceil(q * n) - 1))",
                "p95_min_samples": 20,
                "p99_min_samples": 100,
                "timeouts_and_errors_retained": True,
                "independent_reader_connection": True,
                "idle_starts_after_startup_scan_done": True,
            },
            "config": {
                "scale": scale,
                "profile": profile,
                "seed": seed,
                "sources": manifest["total_sources"],
                "files": manifest["total_files"],
                "messages_initial": manifest["expected_total"],
                "idle_seconds": idle_seconds,
                "idle_interval": idle_interval,
                "append_probes": append_probes,
                "append_timeout": append_timeout,
                "burst_timeout": burst_timeout,
            },
            "corpus_gen_seconds": gen_s,
            "cold_import": cold_report,
            "warm_rescan": warm_report,
            "pure_search": pure_search_report,
            **live_report,
            "integrity": integrity,
        }
    finally:
        if not keep_workdir and root.exists():
            shutil.rmtree(root, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run calibrated v0.8.2 P1 benchmark.")
    parser.add_argument("--scale", choices=("XS", "S", "M", "L", "XL"), default="XS")
    parser.add_argument("--profile", choices=("codex_only", "mixed_agents"), default="codex_only")
    parser.add_argument("--seed", type=int, default=20270102)
    parser.add_argument("--idle-seconds", type=float, default=5.0)
    parser.add_argument("--idle-interval", type=float, default=5.0)
    parser.add_argument("--append-probes", type=int, default=5)
    parser.add_argument("--append-timeout", type=float, default=15.0)
    parser.add_argument("--burst-timeout", type=float, default=30.0)
    parser.add_argument("--sources", type=int, default=None)
    parser.add_argument("--files", type=int, default=None)
    parser.add_argument("--messages", type=int, default=None)
    parser.add_argument("--work-dir", type=Path, default=REPO_ROOT / "work" / "v082-p1" / "tmp")
    parser.add_argument("--keep-workdir", action="store_true")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    report = run_benchmark(
        args.work_dir,
        scale=args.scale,
        profile=args.profile,
        seed=args.seed,
        idle_seconds=args.idle_seconds,
        idle_interval=args.idle_interval,
        append_probes=args.append_probes,
        append_timeout=args.append_timeout,
        burst_timeout=args.burst_timeout,
        sources_override=args.sources,
        files_override=args.files,
        messages_override=args.messages,
        keep_workdir=args.keep_workdir,
    )
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    summary = {
        "scale": args.scale,
        "profile": args.profile,
        "cold_seconds": report["cold_import"]["seconds"],
        "cold_msgs_per_sec": report["cold_import"]["msgs_per_sec"],
        "warm_rescan_s": report["warm_rescan"]["seconds"],
        "idle_cpu_pct": report["pure_idle"]["cpu_pct_mean_single_core"],
        "search_low_p95_ms": report["pure_search"]["low_freq_ms"]["p95"],
        "search_high_p95_ms": report["pure_search"]["high_freq_ms"]["p95"],
        "append_e2e_p50_ms": report["live_append"]["total_e2e_ms"]["p50"],
        "append_e2e_p95_ms": report["live_append"]["total_e2e_ms"]["p95"],
        "burst_all_visible": report["multi_source_burst"]["all_sources_visible"],
        "burst_total_ms": report["multi_source_burst"]["total_elapsed_ms"],
        "fault_recovery_ok": (
            report["fault_recovery"]["half_line_held_cleanly"]
            and report["fault_recovery"]["completed_line_ingested_once"]
            and report["fault_recovery"]["searchable_after_completion"]
        ),
        "integrity_passed": report["integrity"]["passed"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if report["integrity"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
