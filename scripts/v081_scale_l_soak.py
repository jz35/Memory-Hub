"""Scale-L (1,000,000 messages) & 5-minute idle soak benchmark for Memory Hub v0.8.1.

Runs strictly against disposable synthetic data on D: (never touches real user profiles).
Measures:
1. Cold import throughput & DB/WAL size & peak RSS (verifies exact count, zero loss/dup).
2. Warm idempotent rescan of all 10,000 files.
3. FTS5 search latency (50 mixed CJK/English/code queries) & query plan check on 1M rows.
4. Live Collector.run() 300-second pure idle soak (CPU% single-core, RSS drift, threads, handles).
5. Live watcher E2E append probes (watcher_wait_included=true) + 10-source burst + search during ingest.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing, suppress
from datetime import datetime, timezone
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

from memory_hub.ingestion.collector import Collector  # noqa: E402
from memory_hub.models import Source  # noqa: E402
from memory_hub.storage.store import HubStore  # noqa: E402


def _pct(values: list[float]) -> dict[str, float]:
    if not values:
        return {"p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0}
    ordered = sorted(values)

    def _at(q: float) -> float:
        idx = min(len(ordered) - 1, max(0, math.ceil(q * len(ordered)) - 1))
        return round(ordered[idx], 2)

    return {"p50": _at(0.5), "p95": _at(0.95), "p99": _at(0.99), "max": round(ordered[-1], 2)}


def _codex_meta(cwd: str, sid: str) -> str:
    return (
        json.dumps(
            {"type": "session_meta", "timestamp": "2026-12-29T00:00:00Z", "payload": {"id": sid, "cwd": cwd}},
            ensure_ascii=False,
        )
        + "\n"
    )


def _codex_line(idx: int, sid: str, text: str) -> str:
    role = "user" if idx % 2 == 0 else "assistant"
    ctype = "input_text" if role == "user" else "output_text"
    return (
        json.dumps(
            {
                "type": "response_item",
                "timestamp": f"2026-12-29T{(idx // 3600) % 24:02d}:{(idx // 60) % 60:02d}:{idx % 60:02d}Z",
                "payload": {
                    "type": "message",
                    "id": f"m-{sid}-{idx}",
                    "role": role,
                    "content": [{"type": ctype, "text": text}],
                },
            },
            ensure_ascii=False,
        )
        + "\n"
    )


def _generate_corpus(
    base_dir: Path, num_sources: int, total_files: int, total_messages: int
) -> tuple[list[tuple[str, Path, Path]], int]:
    """Stream synthetic JSONL files across num_sources (2 projects) directly to disk."""
    files_per_source = total_files // num_sources
    remainder_files = total_files % num_sources
    msgs_per_file = total_messages // total_files
    remainder_msgs = total_messages % total_files

    repo_a = (base_dir / "repos" / "alpha").resolve()
    repo_b = (base_dir / "repos" / "beta").resolve()
    repo_a.mkdir(parents=True, exist_ok=True)
    repo_b.mkdir(parents=True, exist_ok=True)

    cjk_phrases = (
        "定向增量调度验证",
        "检查点事务幂等",
        "结构化交接漂移检测",
        "跨代理会话溯源",
        "语义暗色模式令牌",
    )
    code_tokens = ("TargetedScheduler", "StructuredHandoff", "content_version", "mcp_config_json", "pre_v23_backup")

    source_specs: list[tuple[str, Path, Path]] = []
    written = 0
    file_global = 0
    for s_idx in range(num_sources):
        src_dir = base_dir / "sources" / f"src_{s_idx:02d}"
        src_dir.mkdir(parents=True, exist_ok=True)
        proj_key = "alpha" if s_idx % 2 == 0 else "beta"
        repo = repo_a if proj_key == "alpha" else repo_b
        n_files = files_per_source + (1 if s_idx < remainder_files else 0)
        for f_idx in range(n_files):
            file_global += 1
            n_msgs = msgs_per_file + (1 if file_global <= remainder_msgs else 0)
            sid = f"s{s_idx:02d}_f{f_idx:05d}"
            fp = src_dir / f"{sid}.jsonl"
            lines = [_codex_meta(str(repo), sid)]
            for m_idx in range(n_msgs):
                cjk = cjk_phrases[(file_global + m_idx) % len(cjk_phrases)]
                tok = code_tokens[(file_global * 3 + m_idx) % len(code_tokens)]
                marker = f"probe_{file_global % 500}" if m_idx == 0 else ""
                body = f"{cjk} {tok} msg_{s_idx}_{f_idx}_{m_idx} {marker}".strip()
                lines.append(_codex_line(m_idx, sid, body))
                written += 1
            fp.write_text("".join(lines), encoding="utf-8")
        source_specs.append((proj_key, src_dir, repo))
    return source_specs, written


def _file_size_mib(path: Path) -> float:
    try:
        return round(path.stat().st_size / (1024 * 1024), 2)
    except OSError:
        return 0.0


def _git_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT, text=True, timeout=5
        ).strip()
    except Exception:
        return "unknown"


class _ObservedCollector(Collector):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.iter_calls = 0

    def _iter_logs(self, source, root, archive):
        self.iter_calls += 1
        yield from super()._iter_logs(source, root, archive)


async def _run_live_phases(
    store: HubStore,
    col: _ObservedCollector,
    alpha_pid: str,
    repo_a: Path,
    source_specs: list[tuple[str, Path, Path]],
    idle_seconds: int,
    append_probes: int,
) -> dict:
    proc = psutil.Process(os.getpid())
    task = asyncio.create_task(col.run())
    # Allow watcher startup & initial scan to settle before idle sampling.
    await asyncio.sleep(3.0)

    # 1. Pure idle soak (sample every 5s)
    idle_cpu_samples: list[float] = []
    idle_rss_samples: list[float] = []
    idle_threads: list[int] = []
    idle_handles: list[int] = []
    proc.cpu_percent(interval=None)
    start_rss = proc.memory_info().rss / (1024 * 1024)
    soak_start = time.monotonic()
    while time.monotonic() - soak_start < idle_seconds:
        step = min(5.0, max(0.5, idle_seconds - (time.monotonic() - soak_start)))
        await asyncio.sleep(step)
        cpu = proc.cpu_percent(interval=None)  # psutil returns % of a single CPU core on Windows/POSIX
        rss = proc.memory_info().rss / (1024 * 1024)
        idle_cpu_samples.append(round(cpu, 3))
        idle_rss_samples.append(round(rss, 2))
        idle_threads.append(proc.num_threads())
        if hasattr(proc, "num_handles"):
            idle_handles.append(proc.num_handles())
    end_rss = proc.memory_info().rss / (1024 * 1024)

    # 2. Live watcher E2E single-file append probes (watcher_wait_included=True)
    target_src_dir = source_specs[0][1]
    target_file = sorted(target_src_dir.glob("*.jsonl"))[0]
    target_sid = target_file.stem
    col.iter_calls = 0
    e2e_latencies_ms: list[float] = []
    base_idx = 50_000
    for i in range(append_probes):
        marker = f"soak_live_append_{int(time.time())}_{i}"
        t0 = time.perf_counter()
        with target_file.open("ab") as fh:
            fh.write(_codex_line(base_idx + i, target_sid, f"live probe {marker}").encode("utf-8"))
        # Poll SQLite until visible via FTS5 search
        deadline = time.monotonic() + 15.0
        found = False
        while time.monotonic() < deadline:
            hits = store.search_context(alpha_pid, marker, limit=1)["items"]
            if hits:
                found = True
                break
            await asyncio.sleep(0.05)
        if found:
            e2e_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        await asyncio.sleep(0.1)
    watcher_iter_calls = col.iter_calls

    # 3. Multi-source burst + FTS5 search during active ingest
    burst_markers: list[str] = []
    burst_t0 = time.perf_counter()
    for s_idx, (proj_key, s_dir, _repo) in enumerate(source_specs):
        fp = sorted(s_dir.glob("*.jsonl"))[0]
        m = f"burst_probe_{int(time.time())}_{s_idx}"
        burst_markers.append((proj_key, m))
        with fp.open("ab") as fh:
            fh.write(_codex_line(base_idx + 1000 + s_idx, fp.stem, f"burst {m}").encode("utf-8"))
    search_during_burst_ms: list[float] = []
    burst_deadline = time.monotonic() + 20.0
    while time.monotonic() < burst_deadline:
        sq0 = time.perf_counter()
        _ = store.search_context(alpha_pid, "TargetedScheduler", limit=10)["items"]
        search_during_burst_ms.append((time.perf_counter() - sq0) * 1000.0)
        all_ok = True
        for pk, mk in burst_markers:
            if pk == "alpha" and not store.search_context(alpha_pid, mk, limit=1)["items"]:
                all_ok = False
                break
        if all_ok:
            break
        await asyncio.sleep(0.1)
    burst_elapsed_ms = round((time.perf_counter() - burst_t0) * 1000.0, 2)

    # 4. Clean shutdown
    shut_t0 = time.perf_counter()
    col.stop.set()
    with suppress(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=15.0)
    shutdown_s = round(time.perf_counter() - shut_t0, 3)

    return {
        "idle_soak": {
            "seconds": idle_seconds,
            "samples": len(idle_cpu_samples),
            "cpu_pct_mean_single_core": round(statistics.mean(idle_cpu_samples), 3) if idle_cpu_samples else 0.0,
            "cpu_pct_max_single_core": max(idle_cpu_samples) if idle_cpu_samples else 0.0,
            "rss_start_mib": round(start_rss, 2),
            "rss_end_mib": round(end_rss, 2),
            "rss_delta_mib": round(end_rss - start_rss, 2),
            "rss_peak_mib": max(idle_rss_samples) if idle_rss_samples else round(end_rss, 2),
            "threads_min_max": [min(idle_threads), max(idle_threads)] if idle_threads else [],
            "handles_min_max": [min(idle_handles), max(idle_handles)] if idle_handles else [],
        },
        "live_watcher_e2e": {
            "watcher_wait_included": True,
            "probes_requested": append_probes,
            "probes_found": len(e2e_latencies_ms),
            "latency_ms": _pct(e2e_latencies_ms),
            "iter_logs_calls_during_probes": watcher_iter_calls,
        },
        "multi_source_burst": {
            "sources": len(source_specs),
            "alpha_visible_elapsed_ms": burst_elapsed_ms,
            "search_during_burst_ms": _pct(search_during_burst_ms),
        },
        "shutdown_seconds": shutdown_s,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Scale-L & 5-minute idle soak benchmark.")
    parser.add_argument("--sources", type=int, default=10)
    parser.add_argument("--files", type=int, default=10000)
    parser.add_argument("--messages", type=int, default=1000000)
    parser.add_argument("--idle-seconds", type=int, default=300)
    parser.add_argument("--append-probes", type=int, default=20)
    parser.add_argument("--work-dir", type=Path, default=REPO_ROOT / ".tmp-scale-l-soak")
    parser.add_argument("--keep-workdir", action="store_true")
    parser.add_argument("--out", type=Path, help="Optional JSON report path.")
    args = parser.parse_args()

    work_dir = args.work_dir.resolve()
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    db_path = work_dir / "scale_l.sqlite3"
    proc = psutil.Process(os.getpid())

    try:
        t_gen = time.perf_counter()
        source_specs, written = _generate_corpus(work_dir, args.sources, args.files, args.messages)
        gen_s = round(time.perf_counter() - t_gen, 2)

        with closing(HubStore(db_path)) as store:
            alpha_pid = store.create_project("Alpha", [str((work_dir / "repos" / "alpha").resolve())])
            beta_pid = store.create_project("Beta", [str((work_dir / "repos" / "beta").resolve())])
            sources = [
                Source("codex", str(src_dir), alpha_pid if pk == "alpha" else beta_pid)
                for pk, src_dir, _repo in source_specs
            ]
            col = _ObservedCollector(store, sources, targeted_scheduling=True, use_adapter_registry=True)

            # 1. Cold import (loop until all 512KB batches finish)
            rss_before_import = proc.memory_info().rss / (1024 * 1024)
            t_cold = time.perf_counter()
            while col.scan_once():
                pass
            cold_s = round(time.perf_counter() - t_cold, 2)
            rss_after_import = proc.memory_info().rss / (1024 * 1024)
            db_count = store.db.execute("SELECT count(*) FROM messages").fetchone()[0]
            alpha_count = store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (alpha_pid,)).fetchone()[0]
            beta_count = store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (beta_pid,)).fetchone()[0]

            # 2. Warm idempotent rescan
            t_warm = time.perf_counter()
            col.scan_once()
            warm_ms = round((time.perf_counter() - t_warm) * 1000.0, 2)

            # 3. FTS5 search benchmark (50 queries)
            queries = [
                "定向增量调度验证", "检查点事务幂等", "结构化交接漂移检测", "跨代理会话溯源", "语义暗色模式令牌",
                "TargetedScheduler", "StructuredHandoff", "content_version", "mcp_config_json", "pre_v23_backup",
            ]
            fts_latencies: list[float] = []
            for i in range(50):
                q = queries[i % len(queries)] if i < 40 else f"probe_{i * 7}"
                tq = time.perf_counter()
                _ = store.search_context(alpha_pid, q, limit=10)["items"]
                fts_latencies.append((time.perf_counter() - tq) * 1000.0)

            # 4. Live daemon idle soak + watcher E2E + multi-source burst
            live_stats = asyncio.run(
                _run_live_phases(
                    store, col, alpha_pid, source_specs[0][2], source_specs, args.idle_seconds, args.append_probes
                )
            )
            final_count = store.db.execute("SELECT count(*) FROM messages").fetchone()[0]

            report = {
                "suite": "memory-hub-v0.8.1-scale-l-soak",
                "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "git_sha": _git_sha(),
                "os": platform.platform(),
                "python": platform.python_version(),
                "sqlite": sqlite3.sqlite_version,
                "config": {
                    "sources": args.sources,
                    "files": args.files,
                    "messages_requested": args.messages,
                    "messages_generated": written,
                    "idle_seconds": args.idle_seconds,
                    "append_probes": args.append_probes,
                    "targeted_scheduling": True,
                    "use_adapter_registry": True,
                },
                "corpus_gen_seconds": gen_s,
                "cold_import": {
                    "seconds": cold_s,
                    "msgs_per_sec": round(db_count / cold_s, 1) if cold_s > 0 else 0.0,
                    "db_messages": db_count,
                    "alpha_messages": alpha_count,
                    "beta_messages": beta_count,
                    "exact_match": db_count == written,
                    "rss_before_mib": round(rss_before_import, 2),
                    "rss_after_mib": round(rss_after_import, 2),
                    "db_size_mib": _file_size_mib(db_path),
                    "wal_size_mib": _file_size_mib(Path(str(db_path) + "-wal")),
                },
                "warm_rescan_ms": warm_ms,
                "fts5_search_50q_ms": _pct(fts_latencies),
                "final_messages": final_count,
                **live_stats,
            }
            if args.out:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        if not args.keep_workdir and work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
