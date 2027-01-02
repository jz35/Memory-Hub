# Memory Hub v0.8.2 P1 Calibrated Pre-Optimization Baseline · P1 压测校准与基线报告

Date: 2027-01-02 · Baseline commit: `e28d8c1` (branch `feat/v082-p1-benchmark-calibration`, harness commits `6fa8891`, `792cbb3`)

This report freezes the calibrated v0.8.2 performance and correctness measurement contract and records the pre-optimization baselines across `XS`, `S`, `M` (both `codex_only` and `mixed_agents`), and `L` (`codex_only`, 1,000,000 messages). All runs use synthetic data inside disposable directories and never touch real user profiles.

---

## 1. Frozen Measurement Contract · 冻结测量口径

Implemented by [v082_p1_corpus.py](../../scripts/v082_p1_corpus.py) and [v082_p1_benchmark.py](../../scripts/v082_p1_benchmark.py).

| Parameter | Frozen Rule |
| --- | --- |
| Seed | `20270102` (deterministic role, CJK phrase, English/code token, path token, and periodic `>1,200`-char multi-chunk messages every 50th record) |
| Scale matrix | `XS` (1s/10f/1K), `S` (3s/100f/10K), `M` (5s/1Kf/100K), `L` (10s/10Kf/1M), `XL` (20s/50Kf/5M optional) |
| Profiles | `codex_only` (pure Codex JSONL) and `mixed_agents` (round-robin across `codex`, `claude`, `cursor`, `antigravity`, and declarative `custom-0123456789abcdef0123456789abcdef` matching [custom-agent-jsonl.json](../../examples/custom-agent-jsonl.json)) |
| Percentile algorithm | Nearest-rank: `idx = min(n - 1, max(0, ceil(q * n) - 1))` |
| Sample adequacy | `p95_observation_only = (n < 20)`; `p99_observation_only = (n < 100)` |
| Non-blocking search | Dedicated `SearchReaderWorker` owning an independent `HubStore` SQLite connection on a single-thread executor (never blocks the `Collector.run()` asyncio event loop or shares its lock) |
| Idle sampling gate | Starts strictly after `_CalibratedCollector.startup_scan_done` fires post-initial `_scan()`; covers 2 full 60s rescan cycles at Scale-L (`130 s`) and 1 full cycle at Scale-M (`70 s`) |
| Multi-source burst | Simultaneously appends 1 unique alphanumeric marker to **every source across both Alpha and Beta**, polling all sources concurrently with zero-drop timeout/error retention |
| Error & timeout policy | Every timeout and exception is preserved in `timeouts` / `errors` / `per_source`; never silently dropped |
| Per-record integrity | Streaming check over every initial + live + concurrent + burst + fault-recovery message verifying: stable identity (`native_key`), exact content (`text`), resolved source path (`source`), project isolation (`project_id`), and within-source order (`seq`) |
| Lock instrumentation | `MEMORY_HUB_LOCK_TIMING=1` enabled before constructing `HubStore` |

### Fault-Injection Verifier Proof

Unit and negative tests in [test_v082_p1_corpus.py](../../tests/scripts/test_v082_p1_corpus.py) and [test_v082_p1_benchmark.py](../../tests/scripts/test_v082_p1_benchmark.py) (`9 passed, 0 failed`):
- Equal-count loss + duplicate (same total row count): **detected** (`missing_count >= 1`, `unexpected_or_duplicate_count >= 1`).
- Cross-project swap (same total & per-project counts): **detected** (`project_mismatch_count == 2`).
- Within-source `seq` inversion: **detected** (`order_violation_count >= 1`).
- Unreachable burst targets (0.4s timeout): **retained** (`all_sources_visible=False`, `timeouts=2`, both sources kept in `per_source`).
- Slow `SearchReaderWorker` query (250 ms) alongside 20 ms asyncio ticker: **non-blocking** (`jitter < 150 ms`).
- Exact substring marker checks prevent FTS5 OR-tokenization false positives across sibling sources (caught and fixed during harness authoring).

---

## 2. Measurement Differences vs Historical v0.8.1 Report

Do **not** divide historical [scale-l-soak-report.md](scale-l-soak-report.md) figures directly by calibrated P1 numbers:

1. **Event-loop isolation**: v0.8.1 ran synchronous `search_context` on the same event loop/connection as `Collector.run()`, inflating live append P95 to `5,613 ms` and Alpha burst to `41.06 s`. P1 uses an independent `SearchReaderWorker` connection, revealing the true baseline append P50/P95 (`975.1 / 991.5 ms`) and 10-source burst (`3.06 s`).
2. **Burst coverage**: v0.8.1 timed only Alpha sources; P1 appends to and polls **all 10 sources across Alpha and Beta**.
3. **Corpus realism**: P1 includes periodic `>1,200`-char multi-chunk messages (every 50th record), path tokens, and a separate `mixed_agents` profile across all 5 real adapters (explaining the larger DB size: `1,278.6 MiB` vs `1,116.4 MiB`).
4. **Idle window & CPU metric**: v0.8.1 slept a fixed `3 s` then sampled `psutil.cpu_percent()` for `300 s`; P1 waits on `startup_scan_done` and computes `delta(user+sys) / delta_wall` over `130 s` (2 full 60s rescan cycles at Scale-L).
5. **Integrity guarantee**: v0.8.1 checked aggregate counts only; P1 stream-verifies every single one of the `1,000,036` records for identity, content, source, project, and within-source order.

---

## 3. Calibrated Pre-Optimization Baseline Matrix · 校准基线总表

Environment: `Windows-11-10.0.26300-SP0` / NTFS / Python `3.13.1` / SQLite `3.45.3` / 32 logical CPUs / 15.69 GiB RAM.

### A. Ingestion, Storage, Idle & Live Visibility

| Run | Sources / Files / Msgs | Cold Import (s, msgs/s) | DB / WAL (MiB) | Write I/O (MiB) | Warm Rescan (s) | Idle CPU% (1-core, window) | Idle `_iter_logs` / Files | Idle Peak RSS (MiB, Δ) | Append E2E P50 / P95 (ms) | Burst All-Visible (ms, P50/P95) | Integrity |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `XS codex_only` | 1 / 10 / 1,000 | 1.53 s (`652.5/s`) | 0.00 / 5.12 | 4.3 | 0.023 s | 1.24% (5 s) | 0 / 0 | 106.08 (`+0.92`) | 934.1 / 1,115.2* | 929.3 (929.3/929.3*) | PASS (`1,012`) |
| `XS mixed_agents` | 5 / 10 / 1,000 | 1.38 s (`724.2/s`) | 0.00 / 5.09 | 4.3 | 0.037 s | 1.87% (5 s) | 0 / 0 | 105.66 (`+0.90`) | 985.8 / 1,114.3* | 1,980.3 (928.4/1,980.3*) | PASS (`1,016`) |
| `S codex_only` | 3 / 100 / 10,000 | 7.77 s (`1,286.4/s`) | 10.62 / 39.52 | 126.1 | 0.195 s | 0.73% (15 s) | 0 / 0 | 128.37 (`+0.90`) | 972.9 / 1,160.2* | 920.1 (919.1/920.0*) | PASS (`10,019`) |
| `S mixed_agents` | 5 / 100 / 10,000 | 7.93 s (`1,261.4/s`) | 10.77 / 40.48 | 126.2 | 0.312 s | 0.73% (15 s) | 0 / 0 | 127.95 (`+0.89`) | 976.6 / 1,253.5* | 1,967.8 (921.5/1,967.8*) | PASS (`10,021`) |
| `M codex_only` | 5 / 1,000 / 100,000 | 88.16 s (`1,134.2/s`) | 127.76 / 41.52 | 2,834.1 | 1.764 s | 5.53% (70 s) | 9 / 1,867 | 222.05 (`+0.51`) | 962.7 / 1,191.5* | 1,564.3 (529.8/1,564.2*) | PASS (`100,021`) |
| `M mixed_agents` | 5 / 1,000 / 100,000 | 105.95 s (`943.8/s`) | 130.13 / 41.61 | 2,834.8 | 2.601 s | 6.94% (70 s) | 9 / 1,884 | 222.10 (`-0.02`) | 975.2 / 1,146.2* | 1,489.8 (458.5/1,489.7*) | PASS (`100,021`) |
| **`L codex_only`** | **10 / 10,000 / 1,000,000** | **1,387.81 s (`720.6/s`)** | **1,278.61 / 44.06** | **42,946.5** | **17.114 s** | **26.12% (130 s)** | **19 / 19,898** | **359.56 (`+1.60`)** | **975.1 / 991.5** | **3,056.1 (2,018.2/3,056.1*)** | **PASS (`1,000,036`)** |

\* Asterisk indicates `p95_observation_only = true` (`n < 20`). Every run passed `fault_recovery` (`half_line_held_cleanly`, `completed_line_ingested_once`, `searchable_after_completion`) with `0` timeouts and `0` errors.

### B. FTS5 Search Latency Matrix (Independent `SearchReaderWorker`, ms)

| Run | Cold High | Low-Freq P50 / P95* | High-Freq P50 / P95 | Mixed 50q P95 | Repeated Cache P50 | Concurrent R/W P50* | Filtered 3-Page Dup IDs |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `XS codex_only` | 45.87 | 2.79 / 25.51 | 4.51 / 8.11 | 6.17 | 1.10 | 4.22 | 0 |
| `XS mixed_agents` | 43.92 | 2.10 / 11.79 | 4.05 / 5.83 | 4.62 | 1.01 | 3.86 | 0 |
| `S codex_only` | 83.28 | 4.92 / 53.32 | 30.86 / 37.83 | 34.74 | 4.73 | 29.47 | 0 |
| `S mixed_agents` | 100.27 | 1.17 / 39.19 | 26.11 / 34.89 | 46.19 | 4.50 | 25.74 | 0 |
| `M codex_only` | 352.26 | 1.50 / 3.75 | 274.79 / 390.13 | 374.93 | 40.98 | 261.74 | 0 |
| `M mixed_agents` | 399.53 | 1.47 / 3.52 | 350.96 / 448.57 | 416.58 | 44.16 | 257.59 | 0 |
| **`L codex_only`** | **8,593.20** | **7.34 / 22.33** | **8,034.58 / 8,956.31** | **9,544.12** | **8,292.77** | **9,883.91** | **0** |

### C. Scale-L Staged Attribution & Root-Cause Breakdown

1. **High-Frequency Search (`TargetedScheduler`, 204,000 raw FTS5 hits → 100,000 Alpha candidates → 10 returned)**:
   - `EXPLAIN QUERY PLAN`: `MATERIALIZE hit` → `SCAN message_fts VIRTUAL TABLE INDEX 0:M3` → `SCAN hit` → `SEARCH m USING INDEX sqlite_autoindex_messages_1 (id=? AND rowid<?)` → `SEARCH s USING COVERING INDEX sqlite_autoindex_sessions_1 (id=?)` → `USE TEMP B-TREE FOR GROUP BY`.
   - `sql_ms`: **6,105.65 ms (77.5%)** — unbounded CTE materialization + temp B-tree group-by.
   - `page_excerpt_ms`: **1,237.50 ms (15.7%)** — `Search.page()` runs a **second** `message_fts MATCH ?` scan for long rows (>1,024 chars) across all 204K postings just to locate chunk numbers for the 10 returned rows.
   - `python_score_ms`: **512.18 ms (6.5%)** — Python `blend_scores()` over 100,000 dicts.
   - `body_fetch_ms`: **0.93 ms (0.01%)**.
   - `unattributed_ms`: **19.14 ms (0.24%)** — query expression building, `max(seq)` snapshot query, and thread-executor handoff.
   - **Cache miss cliff**: `repeated_cache_hit_ms` jumps to **`8,292.77 ms`** at Scale-L because `Search.ranked_hits()` refuses to cache results with `len(ranked) > 50,000` (100,000 Alpha candidates exceed the cap).
2. **Low-Frequency Search (`probe_14`, 20 raw FTS5 hits → 10 Alpha candidates)**:
   - `sql_ms`: `5.87 ms`, `python_score_ms`: `0.07 ms`, `body_fetch_ms`: `0.11 ms`, `page_excerpt_ms`: `0.62 ms`, `unattributed_ms`: `3.47 ms` (expression parsing + snapshot query), `total_ms`: `10.14 ms`.
3. **Live Watcher E2E Append (Scale-L, `n=20`, independent reader)**:
   - `write_to_notify_ms` (P50 / P95): **`321.27 / 399.71 ms`** (`watchfiles` polling/coalescing interval).
   - `notify_to_enqueue_ms` (P50 / P95): **`2.91 / 3.59 ms`**.
   - `enqueue_to_commit_ms` (P50 / P95): **`591.15 / 690.72 ms`** (`Collector.run()` sleeps up to `1.0 s` in `asyncio.wait_for(self.stop.wait(), timeout=1)` before waking to drain `_targeted_ready`!).
   - `commit_to_fts_visible_ms` (P50 / P95): **`32.73 / 49.12 ms`** (50 ms async poll interval).
   - `unattributed_ms` (P50 / P95): **`0.00 / 0.00 ms`**.
4. **Idle CPU & Rescan Amplification (Scale-L, `130 s`, 26 samples)**:
   - Mean single-core CPU: **`26.115%`** (max sample **`99.683%`**), `19` `_iter_logs` calls / **`19,898`** files enumerated across two unconditional 60 s fallback rescans, `lock_wait_p95 = 0.004 ms` (`19,938` lock samples), `threads: 8–12`, `handles: 230–238`.
5. **Cold Import Write Amplification (Scale-L, 1,000,000 msgs)**:
   - **`42,946.5 MiB` (41.94 GiB) written** and **`30,734.2 MiB` read** for a **`1,278.6 MiB` SQLite DB** (~**33.6× write amplification** — ~44 KB written per message), driving `720.6 msgs/s`.
6. **Peak RSS Note**:
   - Cold import RSS stayed `63.9 MiB`, but after high-frequency 100K-candidate searches + 130s idle soak, RSS climbed to **`359.56 MiB`** (exceeding the tentative `<300 MiB` search RSS budget; stable during idle with only `+1.60 MiB` drift across 130s).

---

## 4. Unattributed Time Accounting · 未归因耗时说明

| Location | Measured `unattributed_ms` | Suspected Cause |
| --- | ---: | --- |
| Live append E2E (all scales) | `0.00 ms` (P50 & P95) | Fully decomposed across write→notify→enqueue→commit→visible |
| Search decomposition (low-freq, L) | `3.47 ms` | `jieba`/query expression construction, `max(seq)` query, `EXPLAIN QUERY PLAN` overhead, and `COUNT(*)` |
| Search decomposition (high-freq, L) | `19.14 ms` | Same fixed overhead + executor handoff + GC of 100K-element candidate dicts |

---

## 5. Next Step · 下一步

Calibrated pre-optimization baselines and the per-record integrity verifier are frozen. Proceed to **P2 (`feat/v082-p2-correctness-recovery`)** to fix the confirmed Antigravity non-registry silent-skip and watcher-exception non-restart defects with failing-first regression tests.
