# Memory Hub v0.8.0 · Release & Acceptance Report

Date: 2026-12-29 · Status: v0.8.0 Desktop & Source Release

v0.8.0 completes the modular monolith foundation, unified agent adapter contract, targeted incremental collection with 13–21× faster hot paths, device-level source onboarding and 5-capability status UI, redesigned v4 editorial Markdown reader with semantic dark mode, first-class **Antigravity** integration (`capture`, `recall`, `handoff`, MCP, Skill, hooks), role-filtered reader pagination, redirected global config directory support, experimental structured handoffs (Schema v23), and shift-left CI gates.

v0.8.0 完成模块化单体边界、统一 Agent Adapter 契约、定向增量采集与关键热路径 13–21× 提速、设备级来源接入与五维能力状态界面、重设计的 v4 编辑风格 Markdown 阅读器与语义化暗色模式、**Antigravity 正式一等接入**（采集 / 召回 / 交接 / MCP / Skill / Hook）、按角色过滤阅读器分页、全局配置目录重定向支持、实验性结构化交接（Schema v23）以及左移 CI 门禁。

## 1. Delivered Scope (P0–P6) · 交付范围

- **P0 — Reproducible baseline**: Fixed corpus generator, edge-case suite (append, partial line, truncation, rotation, zstd archive, duplicate events, multi-project isolation), and frozen takeover snapshots.
- **P1 — Modular monolith pilot**: Bounded context `src/memory_hub/modules/collaboration/` for `record_review`, ADR-0001..0003, and AST dependency boundary enforcement.
- **P2 — Unified Agent Adapters**: `src/memory_hub/modules/agents/` registry, split 5-capability contract (`capture`, `recall`, `handoff`, `execute`, `review`), built-in Claude/Cursor/Codex parity checks, and declarative JSONL config example (`examples/custom-agent-jsonl.json`).
- **P3 — Targeted incremental collection**: Bounded `TargetedScheduler` with path coalescing, overflow rescan recovery, and `targeted_scheduling` rollback flag.
- **P4 — Device onboarding & bilingual UI**: Device-level log source pause/resume/revoke API (revalidating collaboration queue) and bilingual 5-capability status matrix UI.
- **P5 — Handoff module & offline experiment harness**: `src/memory_hub/modules/handoff/`, Schema v23 `structured_handoffs` table, read-only MCP `get_structured_handoff` / `batch_read_handoff_evidence`, 5-task × 2-freeze-point corpus, and isolated offline experiment runner.
- **P6 — Hot-path speedup, Antigravity acceptance & shift-left gates**: FTS5 `hit` CTE join ordering, WAL/cache tuning, transaction-scoped caches, incremental topic term matcher, Antigravity deep transcript correlation and E2E acceptance test, anti-slop/query-plan/rollback CI gates, and bilingual release documentation.
- **Post-P6 v0.8.0 polish**:
  - **v4 editorial reader UI & semantic dark mode**: Redesigned desktop/web frontend with `light-dark()` tokens, sticky prompt outline, refined code blocks, and KaTeX math rendering.
  - **First-class Antigravity integration (`experimental=False`)**: Real `transcript.jsonl` parsing + `transcript_full.jsonl` truncation recovery, read-only `conversation_summaries.db` workspace & subagent lineage correlation, global MCP (`mcp_config.json`, including 0-byte files), Recall Skill, lifecycle hooks (`SessionStart` / `PreInvocation` debounce / `Stop`), and handoffs.
  - **Role-filtered reader pagination & race fix**: Optional `roles` parameter on `read_conversation` / `/api/ui/messages` (UI requests `user,assistant`) eliminates hidden `tool`-only empty pages and ghost load-more buttons; splits `readerSession` / `readerAppend` generations to survive concurrent `content_version` refreshes; removes the 40-page reload cap.
  - **Redirected global config directory support**: Allows top-level user config directory junctions/symlinks (e.g. Windows `~/.gemini → D:\MovedFromC\dot-gemini`) for global integrations while strictly confining project-level configs and rejecting nested escapes.

## 2. Performance Benchmarks · 性能实测

Environment: **Windows 11 / NTFS / Python 3.13.1 / SQLite 3.45.3** (`watcher_wait_included=false`, scan-to-searchable; macOS polling overhead was **not** measured locally).

### Scale-S (3 sources, 100 files, 10,000 messages)

| Metric | v0.7.3 Baseline | v0.8.0 Final | Change |
| --- | ---: | ---: | --- |
| Single-file append P50 | `191.61 ms` | `9.13 ms` | **21.0× faster** |
| Single-file append P95 | `214.49 ms` | `10.93 ms` | **19.6× faster** |
| Files enumerated / append | `100.0` | `0.0` | Zero full-dir scan |
| FTS5 `search_context` (warm) | `20.75 ms` | `~1.6 ms` | **13.0× faster** |
| Warm idempotent rescan | `179.0 ms` | `19.6 ms` | **9.1× faster** |
| Cold import (incl. ~1.57 s one-time `jieba` dict load) | `21.09 s` (`474.3 msgs/s`) | `5.26 s` (`1,900.5 msgs/s`) | **4.0× faster** |
| Peak RSS / SQLite size | `99.77 MiB` / `15.07 MiB` | `115.14 MiB` / `15.09 MiB` | Exact count match |

> Note on cold import: A fresh Python process pays ~1.57 s once for `jieba` dictionary `marshal.load` to preserve CJK search quality. Per-file atomic commits are also kept intact for crash recovery.

### Scale-M (5 sources, 1,000 files, 100,000 messages)

| Metric | v0.8.0 Final |
| --- | ---: |
| Cold import | `77.64 s` (`1,288.0 msgs/s`) |
| Warm rescan (1,000 files) | `138.7 ms` |
| Single-file append P50 / P95 | `10.87 ms` / `20.58 ms` (**24.3× below 500 ms target**) |
| Files enumerated / append | `0.0` |
| Peak RSS / SQLite size | `135.38 MiB` / `143.71 MiB` |
| Exact count match & edge suite | `true` (0 loss / dup / OOO / leak) |

## 3. Antigravity Acceptance Matrix (Synthetic Fixtures) · Antigravity 验收矩阵

Verified by `tests/acceptance/test_antigravity_acceptance.py`:

| Criterion | Result |
| --- | --- |
| Deep `<conv-id>/.system_generated/logs/transcript.jsonl` + ancestor `metadata.json` correlation | Pass |
| Sibling `transcript_full.jsonl` deduplication (zero duplicate messages) | Pass |
| Ambiguous multi-workspace & missing-metadata held in `unassigned`; unauthorized project blocked | Pass |
| Targeted incremental append with `0` directory enumerations & partial-line hold | Pass |
| Unknown event format emits warning diagnostic without dropping later valid messages | Pass |
| DB close/reopen checkpoint resume (0 duplicates/loss) & pause revocation | Pass |
| P5 `StructuredHandoff` batch evidence query scoped to authorized project | Pass |
| Capability matrix status | **`experimental=False`** (promoted after real-device capture, MCP, Skill, and hooks verification) |

## 4. P5 Handoff Experiment Summary · P5 交接实验汇总

- Executed **strictly offline** (`offline_only=true`, `live_llm_called=false`, seed `20261226`, `max_chars=2400`).
- Pilot (2 tasks × 1 freeze point × 4 groups = 8 controlled + 2 G0): G0/G3/G4 100%, G1/G2 50% (G2 truncated 1/2), paired G4 vs G3: **2 wins / 0 ties / 0 losses** (tie on pass rate; lower redundant ratio in offline proxy).
- Full offline (5 tasks × 2 freeze points × 4 groups = 40 controlled + 10 G0): G0/G3/G4 100%, G1 30%, G2 80% (G2 truncated 2/10), paired G4 vs G3: **10 wins / 0 ties / 0 losses**.
- **Default policy**: `live_model_pre_experiment` is **`not_run_unauthorized_offline`**. Legacy G3 remains the default path (`structured_handoff_experimental = false`) and G4 remains opt-in experimental.

## 5. Rollback Drills · 回退开关验证

Verified by `tests/acceptance/test_v080_rollback_and_perf_gates.py`:

| Switch / Mechanism | Rollback Behavior |
| --- | --- |
| `targeted_scheduling = false` | Restores legacy `scan_once()` path with identical counts and search hits. |
| `structured_handoff_experimental = false` | Default; MCP `get_structured_handoff` returns `fallback: "legacy_g3"` while `get_handoff` stays unchanged. |
| Schema v22 → v23 upgrade | Creates `pre-v23-*.sqlite3` backup before migrating transactionally; reopens cleanly at v23. |

## 6. Remaining Limitations · 剩余限制

- Real-model P5 takeover pre-experiment requires separate authorization (data scope, accounts, cost cap); legacy G3 remains default.
- macOS builds use ad hoc signatures and are not notarized. Linux amd64 `.deb` is built and tested on Ubuntu 24.04.
- macOS polling overhead and L/XL (1M/5M) stress runs were not executed locally.
