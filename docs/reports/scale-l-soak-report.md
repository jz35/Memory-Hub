# Scale-L (1,000,000 Messages) & 5-Minute Idle Soak Report · 百万级日志挂机压测报告

Date: 2026-12-29 · Baseline commit: `c510e31` (branch `feat/v081-hardening-and-eval`)

## 1. Environment & Workload · 环境与压测配置

- **Platform**: `Windows-11-10.0.26300-SP0` / NTFS / Python `3.13.1` / SQLite `3.45.3`
- **Command**:
  ```powershell
  python scripts/v081_scale_l_soak.py --sources 10 --files 10000 --messages 1000000 --idle-seconds 300 --append-probes 20 --out scale-l-soak.json
  ```
- **Configuration**: 10 Codex JSONL sources across 2 projects (`Alpha` 500,000 + `Beta` 500,000), 10,000 files (100 msgs/file), `targeted_scheduling=true`, `use_adapter_registry=true`, synthetic corpus generated in `32.98 s` (`0` real user profiles touched).

## 2. Measured Results · 实测数据

### Cold Import, Storage & Warm Rescan

| Metric | Result |
| --- | ---: |
| Messages Imported (`exact_match`) | **1,000,000 / 1,000,000** (`Alpha 500,000`, `Beta 500,000`, **0 loss / dup / leak**) |
| Cold Import Duration / Throughput | **1,351.12 s** (`22.5 min`, **740.1 msgs/s**) |
| SQLite Main DB Size / WAL Size | **1,116.39 MiB** (`1.09 GiB`) / **46.89 MiB** |
| Import RSS (`before → after`) | `39.72 MiB → 63.97 MiB` |
| Warm Idempotent Rescan (10,000 files) | **9,173.95 ms** (`9.17 s`) |
| Clean Shutdown Time | **0.014 s** (`14 ms`) |

### 5-Minute Live Daemon Idle Soak (`Collector.run()`, 300 s, 60 samples)

| Metric | Plan §6 Target | Measured Result | Status |
| --- | ---: | ---: | --- |
| Single-core CPU Mean / Max | `< 0.5%` | **20.997%** / **105.9%** | **Miss — see Bottleneck A** |
| RSS Start → End (Delta) | Stable | `162.48 MiB → 148.62 MiB` (**-13.86 MiB**) | **Pass (no leak)** |
| Peak RSS (1M rows, 1.09 GiB DB) | Low / bounded | **169.94 MiB** | **Pass** |
| Threads (`min–max`) | Stable | **3 – 11** | **Pass** |
| OS Handles (`min–max`) | Stable | **161 – 233** | **Pass** |

### FTS5 Search, Live Watcher E2E & Multi-Source Burst

| Metric | Result |
| --- | ---: |
| Selective FTS5 Query (`probe_42`, 20 hits out of 1M rows, separate read-only check) | **25.6 ms** |
| High-Frequency FTS5 Query (`TargetedScheduler`, 200,000 hits out of 1M rows) | **9,385.6 ms** (**Miss — see Bottleneck B**) |
| Mixed 50-Query Suite (40 × 200K-hit terms + 10 × 20-hit terms) P50 / P95 / P99 | **8,954.12 ms / 11,056.89 ms / 14,754.41 ms** |
| Live Watcher E2E Append (`watcher_wait_included=true`, 20/20 found) P50 / P95 / Max | **1,344.54 ms / 5,613.42 ms / 5,633.17 ms** |
| `_iter_logs()` calls during 20 live append probes | **2** (periodic 60 s fallback rescan, not per-append) |
| 10-Source Simultaneous Burst (`Alpha` visible elapsed) | **41,056.47 ms** |
| FTS5 Search (`TargetedScheduler`, 200K hits) During Active Burst | **11,465.8 ms** |

## 3. Three Real Bottlenecks Exposed at 1M Scale · 百万级实测暴露的三个瓶颈

Running Scale-L against the real engine succeeded with **zero OOM, zero data loss, zero memory leak, and 14 ms clean shutdown**, and honestly surfaced three concrete optimization targets for `v0.8.2` / `v0.9.0`:

1. **Bottleneck A — Idle CPU (`21.0%` avg vs `< 0.5%` target)**
   - **Root cause**: `Collector.run()` unconditionally triggers a full 10,000-file `rglob("*")` fallback rescan every `60 s` (`rescan_seconds = 60`). At 10,000 files, each warm rescan costs `9.17 s` (`~15%` CPU duty cycle) on top of `watchfiles` directory watching.
   - **Recommended fix**: Keep `60 s` fallback rescan only when the watcher reports errors/overflow; raise healthy Windows/Linux fallback rescan to `300–900 s` (relying on `ReadDirectoryChangesW` / `inotify` for live updates).

2. **Bottleneck B — Unbounded High-Frequency FTS5 Materialization (`9.4 s` at 200K hits vs `25.6 ms` at 20 hits)**
   - **Root cause**: In our Scale-L synthetic corpus, every one of the 1,000,000 messages contained one of 5 CJK phrases and one of 5 code tokens (200,000 matching rows each). Because `WITH hit AS MATERIALIZED (...)` has no inner top-K pre-truncation before joining `messages` and running `GROUP BY m.id`, SQLite materializes and joins all 200,000 rows to return `LIMIT 10`.
   - **Recommended fix**: Introduce a fast-path or two-stage FTS5 ranking (`ORDER BY bm25(message_fts) LIMIT K` when cardinality is high, with project filtering or covering index) and expand query-plan tests to include high-cardinality terms.

3. **Bottleneck C — Live Watcher E2E Latency & Burst**
   - **Root cause**: `awatch(..., debounce=2000, step=200)` intentionally trades ~1–2 s debounce latency to coalesce rapid bursts, and concurrent `TargetedScheduler` search probes during the burst were dominated by Bottleneck B (`11.5 s`).
   - **Recommended fix**: Consider shortening `debounce` for targeted single-file appends (e.g., `250–500 ms` with per-path coalescing already inside `TargetedScheduler`).

## 4. Limitations · 限制说明

- **Single platform**: Measured on `Windows 11 / NTFS` only. macOS FSEvents/polling overhead was **not** measured locally.
- **Cold import baseline**: Scale-L was measured on `v0.8.1` (`740.1 msgs/s`) without re-running the old `v0.7.3` baseline at 1M rows (on Scale-S, `v0.8.0` cold import was `4.0×` faster than `v0.7.3`).
- **XL (5M messages)** optional stress test was not executed.
