# Memory Hub v0.8.2 P0 Baseline Audit & Feature Map · P0 基线审计与功能地图

Date: 2027-01-02 · Baseline commit: `926942d` (branch `feat/v082-p0-baseline-audit`, audit commits `18f78c9`, `ce1c393`, `973b999`, `ed263f4`)

This report captures the read-only P0 baseline audit for v0.8.2 prior to any production code changes. All measurements use synthetic data, disposable temporary directories, and reproducible scripts in this repository.

---

## 1. Baseline Environment & Frozen Versions · 基线环境与冻结版本

| Item | Value |
| --- | --- |
| Git base / branch | `926942d` (`feat/v081-hardening-and-eval`) → `feat/v082-p0-baseline-audit` (`ed263f4`, 0 tracked dirty files in `src/` & `frontend/`) |
| OS / Machine / Filesystem | `Windows-11-10.0.26300-SP0` / `AMD64` / `NTFS` |
| CPU / RAM | 32 logical CPUs / 15.69 GiB |
| Python / SQLite | `3.13.1` (project `.desktop-build-venv`) / `3.45.3` |
| Node.js / npm | `v24.22.0` / `11.6.2` |
| Test / Lint tools | `pytest 9.2.0` / `ruff 0.17.7` (`coverage.py` not installed; used stdlib `sys.monitoring`) |
| SQLite `SCHEMA_VERSION` | `23` (defined in [migrations.py](../../src/memory_hub/storage/migrations.py)) |
| Frontend bundle check | `npm run build` produced zero content diff against `src/memory_hub/web_dist` (`git diff --ignore-cr-at-eol` empty; LF/CRLF only on Windows) |

### `HubConfig` fields & transition switches ([config.py](../../src/memory_hub/config.py))

19 dataclass fields (plus 1 backward-compatibility property alias):
- Core/paths: `data_dir`, `port=8765`, `sources=[]`, `read_token`, `admin_token`, `auto_roots=[]`, `auto_history=True`, `codex_sessions=""`, `cursor_projects=""`, `antigravity_home=""`.
- Policy/UI/hooks: `allow_agent_handoff_writes=True`, `ui_theme='light'`, `collaboration_defaults={raw_bytes, attempt_seconds: 1800, total_seconds: 5400, rework_limit: 2, review_slots: 2}`, `hook_mode='auto'`, `hook_overview_tokens=500`, `hook_prompt_tokens=800`.
- Transition switches requiring P3/P7 migration review: `targeted_scheduling=True`, `structured_handoff_enabled=True` (with deprecated property alias `structured_handoff_experimental`), `use_adapter_registry=True`.

---

## 2. Feature Map (14 Domains) · 用户行为与实现地图

| ID | User Behavior | Entrypoints | Core Implementation | Key Tests | Compatibility & Test Gaps |
| --- | --- | --- | --- | --- | --- |
| MH-01 | Register sources & ingest Codex/Claude/Cursor/Antigravity/Custom logs incrementally | `Collector`, `/admin/action`, `DiscoveryManager` | `ingestion/{collector,discovery,adapters,codex_archive,custom_sources,oversized_records,targeted_scheduler}.py`, `modules/agents/` | `tests/ingestion/`, `tests/modules/test_agents_*.py`, `tests/acceptance/test_antigravity_acceptance.py` | **Known P2 defect**: `collector.py:358` silently returns for `antigravity` when `use_adapter_registry=False`. Startup scan holds pre-existing logs as `unassigned` if projects are added afterward. 1 symlink test skipped on Windows without elevation. |
| MH-02 | Continuous conversation reader with role filtering, Markdown/code, dark theme | `/api/ui/messages`, `ConversationPane.tsx`, `ConversationReader.tsx` | `retrieval/conversations.py`, `frontend/src/components/ConversationReader.tsx`, `frontend/src/features/conversations/` | `frontend/tests/readerGroups.test.mjs`, `tests/api/test_web.py`, `tests/acceptance/test_v081_eval_suite.py` | Keep `roles=user,assistant` pagination and continuous Markdown reassembly. **Gap**: Playwright browser E2E not run in P0. |
| MH-03 | Project-scoped SQLite FTS5 search with CJK/English terms & filters | `HubStore.search_context`, `/mcp` `search_context`, `/api/ui/*` | `retrieval/{search,text,web_queries}.py` | `tests/retrieval/`, `tests/architecture/test_shift_left_gates.py` | Must preserve strict project isolation & snapshot pagination. **Known P5 bottleneck**: high-frequency terms materialize all hits before `GROUP BY m.id`. |
| MH-04 | Create/rename/pause projects, map paths, enforce authorized roots | CLI/UI/Admin `/admin/action` (`project_add`, etc.), MCP `resolve_project` | `storage/{projects,project_stats}.py`, `ingestion/{autoproject,project_onboarding,source_preview}.py` | `tests/storage/test_store.py`, `tests/storage/test_project_stats.py`, `tests/ingestion/test_autoproject.py`, `tests/api/test_p4_device_onboarding_e2e.py` | Preserve Windows top-level config Junction allowlist vs nested symlink block. |
| MH-05 | Auto-extract, confirm, merge & filter project topics | UI/API/Collector `assign_topic` | `storage/topics.py`, `retrieval/labels.py` | `tests/retrieval/test_labels.py`, `tests/storage/test_store.py` | Preserve cursor wrapper topic cleanup on parser version upgrade. |
| MH-06 | Deterministic stdlib-only lifecycle hooks & offline spool | `memory-hub-hook`, `cli.py hook*`, `/hooks/*` | `integrations/hooks.py`, `api/hooks.py`, `storage/memory_tasks.py` | `tests/integrations/test_hooks.py`, `tests/api/test_hooks_api.py` | Must remain stdlib-only (`http.client`, no `urllib` proxy stalls). **Gap**: `integrations/hooks.py` coverage is `55.72%`; `api/hooks.py` is `56.82%`. |
| MH-07 | Authenticated MCP Streamable HTTP server (29 tools) | `/mcp` | `api/{app,mcp,collaboration_mcp}.py` | `tests/api/test_mcp_transport.py`, `tests/api/test_collaboration_mcp.py` | Preserve DNS rebinding protection & Pydantic bounds. **Gap**: `api/mcp.py` coverage is `68.69%`. |
| MH-08 | Collaboration task proposal, execution, cancel, retry & atomic review | `/api/ui/collaboration/*`, `/mcp`, `CollaborationWorker`, `CollaborationLoop` | `storage/{collaboration,delegation,agent_runs}.py`, `modules/collaboration/`, `integrations/{collaboration_*,automatic_review,task_workspace,task_context,workspace_*,process_control,runner_tools,runners/*}.py`, `frontend/src/features/collaboration/` | `tests/modules/test_collaboration_*.py`, `tests/storage/test_collaboration*.py`, `tests/integrations/`, `frontend/tests/collaboration.test.mjs` | Single-transaction ownership per [ADR-0003](../adr/0003-sqlite-transaction-ownership.md). **Gap**: `integrations/task_context.py` coverage is only `11.90%`. |
| MH-09 | Structured (`structured_v1`, v23) & legacy (`G3`) handoffs | MCP/UI/API handoffs | `modules/handoff/`, `storage/{handoffs,structured_handoffs}.py`, `frontend/src/features/projects/ProjectHandoffs.tsx` | `tests/modules/test_handoff_*.py`, `tests/storage/test_handoffs.py`, `tests/storage/test_p0_review_handoff_behavior.py` | Preserve untrusted-history notice & `[STALE]` drift markers. **Gap**: `modules/handoff/domain/synthesize.py` coverage is `54.17%`. |
| MH-10 | Cross-device pairing, chunked sync, retries & revocation | `SyncClient`, `SyncWorker`, `sync_server` | `sync/`, `sync_server/`, `api/sync_web` routes, `frontend/src/features/sync/SyncSettings.tsx` | `tests/sync/`, `tests/sync_server/`, `tests/api/test_sync_web.py` | Local execution permissions must never replicate. **Gap**: `sync_server/__main__.py` coverage is `0.0%`. |
| MH-11 | Independent read/admin/UI/CSRF/capture/recall/execute/write auth | `LocalAuth`, `BrowserSessions`, `AgentRegistry` | `api/{auth,web,admin}.py`, `modules/agents/application/capability_matrix.py`, `integrations/collaboration_policy.py` | `tests/api/test_collaboration_auth.py`, `tests/api/test_server.py`, `tests/modules/test_agents_capability_matrix.py`, `frontend/tests/capabilities.test.mjs` | Missing capability/grant defaults to deny per [ADR-0002](../adr/0002-unified-agent-adapter-contract.md). |
| MH-12 | Desktop wrapper, single-instance lock, tray, folder picker & `web_dist` | `memory-hub-desktop` | `desktop/` (10 files), `frontend/src/` (42 files), `packaging/` | `tests/desktop/` | **Gap**: `desktop/` overall coverage is `60.33%` (`collaboration_helper.py` `0%`, `macos.py` `32.41%`, `app.py` `46.36%`). macOS runtime untested on Windows. |
| MH-13 | Transactional SQLite schema (v1–v23) & legacy config upgrades | `Database`, `migrations.py`, `HubConfig.load` | `storage/{database,migrations}.py`, `config.py` | `tests/storage/test_*_migration.py`, `tests/acceptance/test_v080_rollback_and_perf_gates.py` | Must keep pre-upgrade backup and migrate `use_adapter_registry=false` & `structured_handoff_experimental` safely. |
| MH-14 | Crash, truncation, watcher error & offline backup restore recovery | `memory-hub restore`, `Collector.run`, `WorkspaceRecovery` | `cli.py`, `ingestion/collector.py`, `integrations/workspace_recovery.py`, `sync_server/backup.py` | `tests/ingestion/test_collector_concurrency.py`, `tests/integrations/test_workspace_recovery.py`, `tests/sync_server/test_sync_server_backup.py` | **Known P2 defect**: `collector.py:1134` does not restart `awatch` after watcher exception when root list is unchanged. **Gap**: `cli.py` coverage is `53.70%`. |

---

## 3. Frozen Production LOC Inventory & Exclusion Rules · 冻结生产代码行数

Frozen manifest: [v082_p0_baseline_manifest.json](../../tests/fixtures/v082_p0_baseline_manifest.json) (generated by [v082_p0_audit.py](../../scripts/v082_p0_audit.py), verified by [test_v082_audit_contracts.py](../../tests/architecture/test_v082_audit_contracts.py)).

- **Backend rule**: Git-tracked `src/memory_hub/**/*.py` → **26,176 lines** (151 files).
- **Frontend rule**: Git-tracked `frontend/src/**/*.{ts,js,tsx,jsx,vue,css,scss}` excluding `*.test.*`, `*.spec.*`, `*/__tests__/*`, `frontend/tests/**` → **6,450 lines** (42 files).
- **Excluded test files**: `frontend/tests/capabilities.test.mjs`, `frontend/tests/collaboration.test.mjs`, `frontend/tests/readerGroups.test.mjs`.
- **Combined baseline**: **32,626 lines** (193 files) | **Target ceiling**: **≤ 16,313 lines** (required net cut: **≥ 16,313 lines**).

| Module / Scope | Files | Physical LOC | Share | Line Coverage |
| --- | ---: | ---: | ---: | ---: |
| `storage/` | 21 | 5,563 | 17.05% | 90.16% |
| `integrations/` | 29 | 5,505 | 16.87% | 82.56% |
| `modules/` | 41 | 4,491 | 13.77% | 87.49% |
| `ingestion/` | 12 | 3,388 | 10.38% | 82.82% |
| `api/` | 11 | 2,192 | 6.72% | 86.10% |
| `sync/` | 8 | 1,528 | 4.68% | 89.80% |
| `desktop/` | 10 | 1,292 | 3.96% | 60.33% |
| `retrieval/` | 6 | 925 | 2.84% | 95.99% |
| `root` (`src/memory_hub/*.py`) | 8 | 649 | 1.99% | 83.65% |
| `sync_server/` | 5 | 643 | 1.97% | 82.83% |
| `frontend/src/` | 42 | 6,450 | 19.77% | — (JS unit tests only) |
| **Total** | **193** | **32,626** | **100.00%** | **84.52% (Python)** |

### Large files (> 450 physical lines) & Static Graph Findings

- **9 files exceed 450 lines**: `frontend/src/style.css` (`1,796`), `src/memory_hub/storage/collaboration.py` (`1,689`), `src/memory_hub/storage/memory_tasks.py` (`1,420`), `src/memory_hub/ingestion/collector.py` (`1,171`), `frontend/src/App.tsx` (`751`), `src/memory_hub/sync/client.py` (`673`), `src/memory_hub/integrations/hooks.py` (`588`), `src/memory_hub/integrations/clients.py` (`579`), `src/memory_hub/api/web.py` (`474`).
- **Import cycles**: `0` module cycles inside `modules/`; `2` real file cycles:
  1. `src/memory_hub/config.py` ↔ `src/memory_hub/sync/identity.py`
  2. `src/memory_hub/ingestion/discovery.py` ↔ `src/memory_hub/modules/agents/public.py` → `infrastructure/default_registry.py` → `infrastructure/builtin_capture.py` (causes an 8-package top-level SCC across `api`, `ingestion`, `integrations`, `modules`, `retrieval`, `root`, `storage`, `sync`).
- **Unreachable frontend files from `main.tsx`**: `frontend/src/features/projects/ProjectOverview.tsx` (77 LOC, **0 callers repo-wide**, hardcoded Chinese strings), `frontend/src/features/collaboration/preview.tsx` (66 LOC) & `previewData.ts` (71 LOC, standalone dev review entry), `frontend/src/env.d.ts` (1 LOC, TypeScript ambient declaration).
- **Thin pass-through wrappers (≤ 8 lines single-call)**: `162` candidates flagged across Python (`api/admin.py`, `api/collaboration*.py`, `api/mcp.py`, `storage/store.py`, etc.); many are intentional FastMCP/Starlette endpoint adapters or facade methods.

---

## 4. Whole-Repo 6-Category Audit Ledger · 全仓六类审计台账

Categories: `无用` (dead/unused), `重复` (duplicated), `过渡` (transitional/legacy path), `必要兼容` (required compat), `需重设` (needs redesign), `必要业务` (irreducible core logic).

Conservative and expected net LOC reductions below are **strictly non-overlapping** (each duplicate pair is counted only once in its owning subsystem):

| Subsystem / Item | Category | Callers / Replacement Path | Risk & Existing Tests | Conservative Net Cut | Expected Net Cut |
| --- | --- | --- | --- | ---: | ---: |
| `frontend/src/features/projects/ProjectOverview.tsx` (77 LOC) | 无用 | 0 callers repo-wide | Very low; `npm run build` | 77 | 77 |
| `frontend/src/features/collaboration/{preview,previewData}.*` (137 LOC) | 过渡 | Standalone review entry only; verify dev need before removing | Low; dev-only | 0 | 137 |
| `frontend/src/style.css` + `App.tsx` + feature components (6,236 LOC) | 必要业务 / 重复 | Deduplicate repeated panel/form patterns & unused CSS selectors | Medium; needs Playwright visual check | 203 | 406 |
| `ingestion/collector.py` legacy non-registry `_iter_logs`/`_sync` + `targeted_scheduling=False` fallback | 过渡 | Single `CaptureAdapter` + event-driven scheduler path | Medium; `tests/ingestion/` + P2/P3 tests | 300 | 600 |
| `ingestion/discovery.py` + `modules/agents/infrastructure/builtin_capture.py` duplicate file walk & header read | 重复 / 需重设 | One shared safe directory walker & header helper (breaks file cycle) | Medium; `tests/ingestion/test_discovery.py` | 150 | 300 |
| `modules/agents/infrastructure/*` duplicated `read()`/`resolve()`/`discover()` boilerplate + `jsonl_reader.py` overlap | 重复 | Base mixin / single shared incremental JSONL reader | Low–Med; `tests/modules/test_agents_*.py` | 300 | 620 |
| `modules/agents/infrastructure/legacy_compat.py` & `application/parity.py` + package ceremony | 过渡 / 必要兼容 | Retire `parity.py` after P3; keep minimal stored-checkpoint dict codec | Low; `tests/modules/test_agents_*.py` | 150 | 330 |
| `storage/collaboration.py` (1,689), `memory_tasks.py` (1,420), `handoffs.py` (217), `store.py` (251) | 必要业务 / 重复 / 需重设 | Share SQL/pagination/sanitize helpers, trim pure pass-through facades & dead compat paths | High; ADR-0003 transactional integrity, `tests/storage/` | 300 | 750 |
| `integrations/task_context.py` (170, 11.9% cov) vs `task_workspace.py` (441) Git env/path/snapshot duplication | 重复 | Shared Git helper & safe path/digest utility | Medium; add focused tests for `task_context.py` first | 100 | 220 |
| `integrations/` runners, policy, `clients.py` (579), `hooks.py` (588), workers | 必要业务 / 重复 | Consolidate runner/process/hook helpers; keep `hooks.py` stdlib-only | Med–High; `tests/integrations/` (174 tests) | 250 | 630 |
| `api/` (`admin`, `web`, `mcp`, `collaboration*`, `hooks`) | 必要业务 / 重复 | Collapse thin route/action wrappers & shared validation/error helpers | Medium; `tests/api/` | 120 | 280 |
| `sync/` (1,528) & `sync_server/` (643) | 必要业务 / 重复 | Share protocol/validation helpers; break `config.py <-> sync/identity.py` cycle | High; dual-peer `tests/sync*` | 80 | 210 |
| `desktop/` (1,292) | 必要业务 / 必要兼容 | Trim trivial wrappers; keep Win/macOS platform hooks & single-instance lock | Medium; `tests/desktop/` + real OS checks | 60 | 140 |
| `retrieval/` (925) | 必要业务 / 需重设 | P5 SQL/query optimization; minor helper cleanup | High; exact equivalence / `tests/retrieval/` | 30 | 80 |
| `root` (`config.py`, `cli.py`, `models.py`, `runtime.py`) | 必要兼容 / 过渡 | Remove `structured_handoff_experimental` alias & legacy switch after config migration | Low; config upgrade tests | 30 | 70 |
| **Total (Non-Overlapping)** | — | — | — | **2,150** | **4,850** |

---

## 5. 50% LOC Halving Feasibility Review · 代码减半可行性评审

> **Verdict: Cannot safely reach ≤ 16,313 LOC without removing product capabilities.**
> This is an empirical gate finding, not a unilateral target reduction.

| Metric | Physical LOC |
| --- | ---: |
| Frozen baseline (`926942d`) | **32,626** (`26,176` backend + `6,450` frontend) |
| Target ceiling (`≤ 50%`) | **16,313** |
| Required net cut | **≥ 16,313** |
| Measured non-overlapping duplication (`window=6`) | **606** normalized lines (`2.05%` combined; `0.0%` frontend) |
| Conservative safe net cut | **2,150** → remaining **30,476** (**shortfall: 14,163 LOC**) |
| Expected safe net cut (including P3 legacy retirement & P7 consolidation) | **4,850** → remaining **27,776** (**shortfall: 11,463 LOC**) |

### Why safe halving has an ~11.5K–14.2K shortfall

Memory Hub's 32,626 lines are predominantly **distinct, tested (84.52% line coverage), single-purpose product code**, not bloated copy-paste:
- **Collaboration + Delegation + Isolated Git Workspaces + Automatic Review** (`storage/collaboration.py`, `modules/collaboration/`, `integrations/collaboration_*`, `task_workspace.py`, `task_context.py`, `workspace_*`, `api/collaboration*`, `frontend/features/collaboration/`): ~8,000+ LOC.
- **Dual-Layer Task Memory + Stdlib Hooks + Structured Handoffs** (`storage/memory_tasks.py`, `integrations/hooks.py`, `modules/handoff/`, `storage/handoffs.py`, `ProjectHandoffs.tsx`): ~4,000+ LOC.
- **Cross-Device Encrypted/Chunked Sync Protocol** (`sync/`, `sync_server/`, `SyncSettings.tsx`): ~2,200+ LOC.
- **Core Ingestion, Unified Agent Registry, Discovery, Codex zstd & Desktop Shell** (`ingestion/`, `modules/agents/`, `desktop/`, `retrieval/`, `api/`): ~11,000+ LOC.
- **Frontend Web UI & Styles** (`style.css`, `App.tsx`, reader, tools, settings): ~6,450 LOC (0.0% measured duplication).

Compressing, minifying, moving logic into scripts/generated files, deleting tests, or weakening permission/migration/error handling are explicitly forbidden.

### Options for Gate Review (Decision Required Before P7 Budget Lock)

1. **Option A (Recommended)**: Keep all current product capabilities intact. Lock a **realistic, evidence-based net reduction target** of **~4,500–6,000 LOC** (landing around **26,600–28,100 LOC**), and spend v0.8.2 budget on the highest user-value goals: P2 correctness fixes, P3 zero legacy production paths, P4–P6 Scale-L performance targets (`<0.5%` idle CPU, `<500ms` high-freq search, `<600s` cold import), breaking the 2 real file cycles, and targeted deduplication.
2. **Option B**: Explicitly **descope entire optional subsystems** (e.g., spin out collaboration execution, sync server, or desktop shell) — requires explicit product/scope authorization because it removes existing shipped features.
3. **Option C**: Authorize a **multi-month ground-up rewrite** targeting 16.3K LOC — high regression risk to Schema v1–v23, security boundaries, and 786 passing tests; not recommended for v0.8.2.

---

## 6. Baseline Verification, Coverage, Duplication & S/M Benchmarks · 基线验证与基准结果

### Automated Verification Matrix

| Check / Command | Scope | Status | Result |
| --- | --- | --- | --- |
| `pytest -q tests/ingestion` | Ingestion unit/integration | **PASS** | `110 passed, 1 skipped` (32.88s; Windows symlink privilege skip in `test_discovery.py:465`) |
| `pytest -q tests/modules` | Modular monolith contracts | **PASS** | `50 passed, 1 warning` (13.49s) |
| `pytest -q tests/retrieval` | FTS5 search & excerpts | **PASS** | `46 passed` (10.23s) |
| `pytest -q tests/storage` | SQLite, migrations, tasks, collab | **PASS** | `108 passed, 2 warnings` (39.07s) |
| `pytest -q tests/integrations` | Hooks, clients, runners, workers | **PASS** | `174 passed, 2 warnings` (458.01s) |
| `pytest -q tests/architecture` | Boundaries, shift-left, P0 contracts | **PASS** | `5 passed` (2.04s) |
| `pytest -q tests/acceptance` | Antigravity, rollback, 50-case eval | **PASS** | `5 passed` (9.28s) |
| `v082_p0_audit.py --with-coverage` (`pytest --import-mode=importlib -q`) | Full Python suite + `sys.monitoring` coverage | **PASS** | `786 passed, 0 failed, 2 skipped, 0 errors, 2 warnings` (938.69s); **84.52%** (`13,207 / 15,625` executable AST stmt lines) |
| `ruff check src tests scripts packaging` | Python lint | **PASS** | `All checks passed!` |
| `frontend$: npm run typecheck` | TypeScript check | **PASS** | Exit `0` |
| `frontend$: npm test` | Frontend unit tests | **PASS** | `9 passed, 0 failed` (428 ms) |
| `frontend$: npm run build` | Vite production build | **PASS** | Exit `0` (740 ms); bundle bytes unchanged vs `web_dist` |
| `frontend$: npm ci` | Clean dependency reinstall | **NOT RUN** | Existing `node_modules` used; avoid mutating lock/network during P0 |
| Live isolated local server check (CLI/HTTP/MCP/auth/restore) | `real_local_http` (synthetic) | **PASS** | `/health` 200; auth 401/403 enforced; append `2→3→3`; `/mcp` 29 tools, zero Beta leak; `restore --backup` ok; temp dir cleaned |
| Playwright browser acceptance / desktop GUI / macOS & Linux | `real_e2e` / cross-platform | **NOT RUN** | Scheduled for P8 product acceptance matrix |

### Code Duplication Baseline ([v082_p0_audit.py](../../scripts/v082_p0_audit.py))

Parameters: `window_lines=6`, `strip_blank_lines=true`, `strip_single_line_comments=true`, `strip_block_comments_non_python=true`, `collapse_internal_whitespace=true`, `overlap_double_counting=false`.

| Scope | Files | Normalized Lines | Unique Duplicated Lines | Duplication % |
| --- | ---: | ---: | ---: | ---: |
| Python (`src/memory_hub/`) | 151 | 23,454 | 606 | **2.58%** |
| Frontend (`frontend/src/`) | 42 | 6,146 | 0 | **0.00%** |
| **Combined** | **193** | **29,600** | **606** | **2.05%** |

Top duplicate cluster (7 occurrences across 5 files): `CaptureAdapter.read()` / `resolve()` boilerplate across `modules/agents/application/ports.py`, `antigravity_adapter.py`, `builtin_capture.py`, `custom_spec_adapter.py`, and `declarative_jsonl_adapter.py`.

### Synthetic S/M Baseline Benchmarks ([v080_p0_baseline.py](../../scripts/v080_p0_baseline.py))

Seed: `20261216` · Windows 11 / NTFS · `watcher_wait_included=false` (scan-to-searchable only; not directly comparable to live watcher E2E numbers).

| Run | Sources / Files / Messages | Cold Import | Warm Rescan | Append P50 / P95 | Avg Files Enum / Append | Peak RSS | SQLite Size | Exact Count / Edge / Freeze |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Scale-S `targeted` | 3 / 100 / 10,000 | 6.60 s (`1,514.8/s`) | 0.141 s | 14.93 / 17.01 ms | 0.0 | 115.24 MiB | 15.13 MiB | PASS / PASS / PASS |
| Scale-S `legacy` | 3 / 100 / 10,000 | 6.33 s (`1,579.0/s`) | 0.112 s | 121.55 / 139.12 ms | 100.0 | 116.25 MiB | 15.15 MiB | PASS / PASS / N/A |
| Scale-M `targeted` | 5 / 1,000 / 100,000 | 81.71 s (`1,223.9/s`) | 0.980 s | 14.14 / 25.18 ms | 0.0 | 135.59 MiB | 143.99 MiB | PASS / PASS / N/A |

- At Scale-M (100K msgs, 1,000 files), cold throughput drops from `1,514.8/s` (S) to `1,223.9/s` (M) and warm rescan reaches `0.980 s` (consistent with the `9.17 s` rescan at 10× scale in [scale-l-soak-report.md](scale-l-soak-report.md)).
- Both targeted runs enumerate **0.0 files per single-file append** vs **100.0** for legacy S.

---

## 7. Next Decision · 下一步决策

1. **Review the 50% LOC halving shortfall** (`11,463–14,163` LOC) and pick Option A, B, or C before P7 budget lock.
2. **Proceed to P1 (calibrated Scale-L benchmark harness)** on a dedicated branch `feat/v082-p1-benchmark-calibration`, keeping P0 baseline measurements untouched as the exact comparison anchor.
