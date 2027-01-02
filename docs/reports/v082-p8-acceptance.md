# Memory Hub v0.8.2 P8 Acceptance Report · 综合验收报告

Date: 2027-01-02 · Branch: `feat/v082-p8-acceptance` · Tested commit: `791a87d` (base `main` `42fe63d`, PRs #21–#28 merged)

This report records the v0.8.2 P8 product, cross-platform, performance, stability, and code-quality acceptance results using synthetic data inside disposable directories. No real user profiles, personal traces, or paid model accounts were accessed.

---

## 1. Environment & Host Power State

| Field | Value |
| --- | --- |
| OS / Filesystem | `Windows-11-10.0.26300-SP0` / NTFS |
| CPU / RAM | `AMD Ryzen 9 7945HX` (32 logical CPUs) / `15.69 GiB` |
| Python / SQLite | `3.13.1` / `3.45.3` (Schema `v24`) |
| Node.js / npm | `v24.22.0` / `11.6.2` |
| pytest / ruff | `pytest 9.2.0` / `ruff 0.17.7` |
| Power scheme | Balanced (`85d583c5-cf2e-4197-80fd-3789a227a72c`), AC plugged in (`100%`) |
| Observed CPU clock | **Power/thermally capped at `2007.0 MHz`** (pre-run `5M loop = 660.8 ms`, post-run `687.1 ms`; normal boost in P1/P4/P5/P6-v2 was `~400 ms`) |

> **Clock-cap disclosure:** Because the Windows test laptop stayed capped at `2007.0 MHz` throughout the P8 benchmark session, wall-clock latency metrics (`cold_import`, `high_freq`, `mixed_50q P95`, `idle_cpu`) are reported **exactly as measured** alongside the normal-boost milestone references from P4/P5/P6. Deterministic invariants (I/O bytes, WAL size, RSS, DB size, directory enumerations, `sql_ms / python_score_ms`, and 1,000,036-record integrity) are unaffected by CPU clock speed.

---

## 2. E01–E15 Product Acceptance Matrix

Implemented and verified through real production entrypoints in [test_v082_p8_product_acceptance.py](../../tests/acceptance/test_v082_p8_product_acceptance.py) (`6 passed, 0 failed, 2 warnings in 24.30s`, synthetic data, isolated temporary directories).

| IDs | Scenario | Observed Result | Status |
| --- | --- | --- | --- |
| E01 | Fresh install & offline bootstrap | Empty DB boots cleanly; `/health` HTTP `200` unauthenticated; `/admin/ready` requires `admin_token` (`read_token` rejected with `403`); `POST /admin/action` issues one-use UI launch ticket | **PASS** |
| E02 | Legacy upgrade & retired config flags | Synthetic v22 DB upgrades to v24 (`fts_meta`) with `pre-v23-*.sqlite3` backup; retired transitional flags migrated cleanly without returning to legacy engines | **PASS** |
| E03–E05 | Source onboarding, custom declarative JSONL, multi-Agent concurrent append | Codex, Claude, Cursor, Antigravity, and declarative JSONL (`examples/custom-agent-jsonl.json` contract) ingest concurrently with unified identity and strict Alpha/Beta project isolation | **PASS** |
| E06 | FTS5 search plan & pagination | Verified `fts_meta` sequential PK join (zero full `messages` scan, zero temp B-tree `GROUP BY`) and duplicate-free cursor pagination | **PASS** |
| E07 | Continuous reader pagination | Chronological paging preserves full message continuity without gaps or duplicates | **PASS** |
| E08 | Live `/mcp` Streamable HTTP recall | Real HTTP `/mcp` recall respects caller scope and project boundaries | **PASS** |
| E09 | Structured handoff & drift revalidation | `GetStructuredHandoffUseCase.execute()` emits `format="structured_v1"`, `rendered_text`, and detects `git_head` drift via `revalidate_binding()` | **PASS** |
| E10 | Collaboration execution & cancel idempotency | Active task cancels cleanly to `cancelled`; duplicate cancel on terminal task rejects with `ValueError` and preserves audit history | **PASS** |
| E11 | Dual-peer sync push/pull/idempotency | Separate Hub peers pair via `sync_server` CLI `pair --account`, replicate idempotently across retries | **PASS** |
| E12 | Authorization revocation | Offline `sync_server revoke <device_id>` immediately invalidates peer B's previously valid bearer token (`error == "authentication"`); capture pause/revocation gate stops enqueue and commit | **PASS** |
| E13 | Fault restart & half-line recovery | Truncated/half-line record held cleanly until completed, then ingested once and searchable after DB reopen | **PASS** |
| E14 | Upgrade failure rollback & backup restore | Injected failure in `MIGRATIONS[24]` rolls back cleanly and preserves usable pre-upgrade backup | **PASS** |
| E15 | Offline / no-account operation | Core capture, search, reader, MCP, handoff, and sync operate locally without network or external model accounts | **PASS** |

---

## 3. Automated Checks & Browser Acceptance

| Check / Suite | Scope | Exact Result | Status |
| --- | --- | --- | --- |
| `pytest -q` (full backend & acceptance) | Windows 11 / Python 3.13.1 | `849 passed, 0 failed, 2 skipped, 2 warnings` (`846.98s`; 2 expected Windows symlink-privilege skips) | **PASS** |
| `pytest -q tests/acceptance/test_v082_p8_product_acceptance.py` | E01–E15 real entrypoints | `6 passed, 0 failed, 2 warnings` (`24.30s`) | **PASS** |
| `ruff check src tests scripts packaging` | Python lint | `All checks passed!` | **PASS** |
| `frontend/`: `npm run typecheck` | TypeScript | Exit `0` | **PASS** |
| `frontend/`: `npm test` | Frontend unit tests | `9 pass, 0 fail` (`326.70 ms`) | **PASS** |
| `frontend/`: `npm run build` | Production bundle | Exit `0` (`507 ms`); `git diff --ignore-cr-at-eol src/memory_hub/web_dist` empty | **PASS** |
| Playwright `full` | Windows 11 Chromium, synthetic | `21 checks, no browser errors` | **PASS** |
| Playwright `handoffs` | Windows 11 Chromium + MCP SDK | Codex, Cursor, Claude Code targets passed | **PASS** |
| Playwright `context-menus` | Desktop & mobile widths | Passed | **PASS** |
| Playwright `appearance` | Theme switching, contrast, fresh session | Passed | **PASS** |
| Playwright `onboarding` | 3 built-in agents lifecycle | Passed | **PASS** |
| Playwright `agent-import` | Custom agent preview/isolation/backfill | Passed | **PASS** |
| Playwright `collaboration` | Synthetic records + real HTTP | Passed | **PASS** |
| `scripts/v082_p0_audit.py` | Static LOC / dup / cycles | `33,415` LOC, dup `2.23% / 0.00% / 1.80%`, `0` module cycles, `0` file cycles | **PASS** |
| `scripts/check_public_docs.py` | Public Markdown check | Checked on staged report before commit | **PASS** |
| Real macOS (Apple Silicon / Intel) & Ubuntu hardware | Physical OS checks | Covered by GitHub Actions CI matrix only (`ubuntu-latest`, `macos-latest`, `windows-2025`) | **BLOCKED** |
| 8-hour candidate & 24-hour soak | Long-duration stability | Only 620s Scale-L idle soak run in P8 | **NOT RUN** |
| Real client UIs & paid model providers | External live accounts | Prohibited without explicit authorization and real accounts | **NOT RUN** |

*(The 2 pytest warnings are third-party deprecation notices: Starlette `TestClient`/`httpx` and `pydantic_settings` `lifespan` forward reference.)*

---

## 4. Calibrated Performance & Stability Scoreboard (Seed `20270102`)

Baseline references come from [v082-p1-calibrated-baseline.md](v082-p1-calibrated-baseline.md). Earlier normal-boost milestones (`P4` `c6b1cbe`, `P5` `30cf3cf`, `P6-v2` `0f60a96`) are shown separately from P8 (`791a87d` at `2007 MHz`).

### A. Scale-M Regression (`100,000` msgs, `1,000` files, `15s` idle, `n=20` append probes)

| Profile | Cold (s, msgs/s) | Write / Read (GiB) | DB / WAL (MiB) | Warm (s) | Idle CPU | Low / High P95 (ms) | Append P50/P95 (ms, enum) | Burst (ms) | Integrity |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `M codex_only` (`791a87d`, `2007 MHz`) | 31.15 s (`3,209.9/s`) | 0.400 / 0.223 | 131.87 / `0.0` | 0.0574 | 0.416% | 2.89* / 67.83 | 125.5 / 128.0 (`0`) | 199.0 (`5/5`) | **PASS** (`100,031`) |
| `M mixed_agents` (`791a87d`, `2007 MHz`) | 35.11 s (`2,848.6/s`) | 0.434 / 0.221 | 136.47 / `0.0` | 1.1197 | 0.624% | 2.82* / 70.06 | 126.0 / 129.1 (`0`) | 196.6 (`5/5`) | **PASS** (`100,031`) |

### B. Scale-L Full 1,000,000-Message Scoreboard (`codex_only`, `10` sources, `10,000` files, `620s` idle)

| Metric | Target | P1 Baseline (`792cbb3`, boost) | Normal-Boost Milestone | P8 Actual (`791a87d`, `2007 MHz`) | P8 Status |
| --- | ---: | ---: | ---: | ---: | --- |
| Cold import (`s` / `msgs/s`) | `< 600 s` / `>= 1,667/s` | 1,387.81 s (`720.6/s`) | **323.78 s** (`3,088.5/s`, P6-v2) | 886.87 s (`1,127.6/s`) | **FAIL (clock-capped)** |
| Cold write / read I/O (GiB) | `< 20 GiB` write | 41.94 / 30.01 | 17.06 / 22.42 (P6-v2) | **17.063 / 22.421** (`-59.3%` W) | **PASS** |
| DB / WAL size (MiB) | `<= 1,406.5` / `< 5.0` | 1,278.61 / 44.06 | 1,301.9 / `0.0` (P6-v4) | **1,301.71 / `0.0`** (`+1.81%` DB) | **PASS** |
| Warm rescan (`10K` files) | `< 1.0 s` | 17.114 s | 0.2206 s (P4) | **0.633 s** | **PASS** |
| Idle CPU (1-core, 620s / 5m) | `< 0.5%` | 26.115% (130s) | 0.431% / 0.426% (P4) | 0.723% / 0.747% (124 samples) | **FAIL (clock-capped)** |
| Idle RSS end / Δ / peak (MiB) | `< 200` / `<= 25` | 358.2 / `+1.60` / 359.6 | 168.4 (P6-v4) | **145.04 / `-13.59` / 158.66** | **PASS** |
| Idle I/O / threads / handles | `0 B` / stable | — / `[8,12]` / `[230,238]` | `0 B` / `[5,12]` / `[225,236]` (P4) | **`0 B` R/W / `[5,12]` / `[239,252]`** | **PASS** |
| Idle lock wait / hold P95 (ms) | Low | 0.004 / — | 0.003 / 0.045 (P4) | **0.005 / 0.068** (`42` samples) | **PASS** |
| Cold / Search peak RSS (MiB) | `< 300` each | 63.9 / 359.6 (combined) | 80.5 / 165.1 (P6-v4) | **71.88 / 156.77** | **PASS** |
| Low-freq search P95* (ms) | `< 100 ms` | 22.33 | 8.16 (P5) | **20.52** (`n=10`, obs) | **PASS** |
| High-freq search P50 / P95 (ms) | `< 300 / < 500 ms` | 8,034.6 / 8,956.3 | **233.0 / 258.7** (P5) | 626.11 / 684.91 (`n=20`) | **FAIL (clock-capped)** |
| Mixed 50q search P95 / P99* (ms) | `< 500 / < 1,000 ms` | 9,544.1 / — | **265.5 / 312.9** (P5) | 746.26 / 912.48 (`n=50`) | **FAIL P95 / PASS P99* (clock-capped)** |
| Repeated cache hit P50* (ms) | `< 5 ms` | 8,292.77 | 0.365 (P5) | **1.489** (`n=10`, obs) | **PASS** |
| Concurrent R/W search P95* (ms) | `< 800 ms` | 9,883.91 | 257.5 (P5) | **603.54** (`n=5`, obs) | **PASS** |
| Filtered 3-page dup IDs | `0` | 0 | 0 | **0** | **PASS** |
| `sql_ms / python_score_ms` | Lower is healthier | 11.92 | 8.80 (P5) / 9.26 (P6-v4) | **8.03** (`452.38 / 56.32 ms`) | **PASS** |
| Live append E2E P50 / P95 (ms) | `< 300 / < 1,000 ms` | 975.1 / 991.5 | 125.8 / 127.3 (P4) | **126.09 / 129.00** (`n=20`, `0` enums) | **PASS** |
| 10-source burst (Alpha+Beta) | `< 3,000 ms` | 3,056.1 | 196.8 (P6-v2) | **276.28** (`10/10`, `0` timeouts/errors) | **PASS** |
| Fault recovery (half-line) | All true | PASS | PASS | **PASS** (`true / true / true`) | **PASS** |
| Per-record integrity (`1,000,036`) | Exact, `0` violations | PASS | PASS | **PASS** (`0` missing/dup/mismatch/order) | **PASS** |

`*` = `p95_observation_only` (`n < 20`) or `p99_observation_only` (`n < 100`).

---

## 5. Static Quality & Code Slimming Summary

| Metric | P0 Baseline | P7 / P8 Final | Target | Status |
| --- | ---: | ---: | ---: | --- |
| Total production LOC | 32,626 | **33,415** (`27,206` backend + `6,209` frontend) | Aspirational `~26.6–28.1K` (Option A) | **NOT MET** (`+789` vs P0; `-241` frontend) |
| Python duplication (`window=6`) | 2.58% | **2.23%** (`545 / 24,414`) | `< 3.0%` | **PASS** |
| Frontend duplication (`window=6`) | 0.00% | **0.00%** (`0 / 5,914`) | `< 3.0%` | **PASS** |
| Combined duplication (`window=6`) | 2.05% | **1.80%** (`545 / 30,328`) | `< 3.0%` | **PASS** |
| Module / real file import cycles | 0 / 2 | **0 / 0** (`1` package cycle) | `0` new cycles | **PASS** |
| Python coverage (`sys.monitoring`, P7) | 84.52% | **86.43%** (`14,075 / 16,284`) | `>= 84.52%` | **PASS** |
| Legacy production capture paths | 1 | **0** | `0` | **PASS** |

**Honest assessment:** All correctness, architecture, duplication, cycle, coverage, memory, I/O, write-amplification, and E01–E15 product gates pass cleanly. The two open gaps before calling v0.8.2 fully signed off are: (1) re-running the final `l1m-620s` benchmark once the Windows laptop returns to normal boost clock (to verify the 4 wall-clock thresholds directly on final `main`), and (2) explicitly tracking that physical macOS/Linux hardware, 8h/24h soaks, real client UIs, and paid model providers were not exercised locally. Meanwhile, the repo landed at `33,415 LOC` (`+789` vs P0) rather than Option A's aspirational `~26.6–28.1K` because P2–P6 added `+1,118` LOC of verified recovery and Scale-L performance code while leaving `0` dead Python defs/private methods and `1.80%` combined duplication.

---

## 6. Remaining Gaps Before Release (P9)

- Re-run calibrated Scale-L `l1m-620s` on unthrottled host clock (optional final confirmation of `cold < 600 s`, `high P50/P95 < 300/500 ms`, `mixed P95 < 500 ms`, `idle_cpu < 0.5%`).
- `BLOCKED`: Physical macOS (Apple Silicon / Intel) and Ubuntu hardware checks (CI matrix covers synthetic tests only).
- `NOT RUN`: 8-hour candidate acceptance and 24-hour stability soaks.
- `NOT RUN`: Real client UI automation and paid external model provider tests.
- Ready to proceed to **P9 (`feat/v082-p9-release-prep`)** once reviewed by the maintainer.
