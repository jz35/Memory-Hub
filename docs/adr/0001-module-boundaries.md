# ADR-0001: Modular Monolith Boundaries · 模块化单体业务边界

- Status: Accepted (v0.8.0 P1)
- Date: 2026-12-24

## Context · 背景

Memory Hub runs as a single local process backed by SQLite. As collection, hooks, handoffs, collaboration, and sync grow, keeping business rules mixed inside `storage/` and `integrations/` raises coupling and makes changes harder to test without I/O.

## Decision · 决策

1. Introduce `src/memory_hub/modules/<name>/` incrementally—create a directory only when real code exists.
2. Target seven bounded contexts:
   - `agents`: device-level agent identity, probe, capabilities, and adapter selection (never grants project execution permission).
   - `projects`: project identity, path mapping, and authorization scope.
   - `memory`: sources, sessions, messages, checkpoints, and search (bulk ingestion keeps direct SQL/streaming).
   - `handoff`: requirements, decisions, evidence selection, and context budgets (references collaboration task versions).
   - `collaboration`: tasks, attempts, approvals, reviews, workspace, and delivery (sole writer of task state transitions).
   - `sync`: cross-device replication, retries, and revocation (never propagates local execution permissions).
   - `settings`: language, theme, and lightweight preferences.
3. Layer rules for complex modules:
   - `domain/`: pure Python rules only; no SQLite, Git, HTTP, MCP, Web, `storage`, `api`, `desktop`, `ingestion`, `integrations`, `sync`, or `sync_server` imports.
   - `application/`: defines ports (`Protocol`) and orchestrates use cases; no SQLite, Web, MCP, or `infrastructure` imports.
   - `infrastructure/`: implements ports over existing SQLite/store adapters.
   - `public.py`: sole cross-module and external entrypoint.
4. Legacy `HubStore` and `Collaboration` stay intact as compatibility facades. Read-heavy paths may retain direct SQL.

## Pilot & Locality Verification · 试点与可扩展性检验

`record_review` is migrated first in `src/memory_hub/modules/collaboration/`. Adding a new review transition rule (e.g., an extra wait condition) requires editing only `modules/collaboration/domain/review.py` and `tests/modules/test_collaboration_review_domain.py`; API, MCP, Loop, and SQLite adapters remain unchanged.

## Enforcement · 约束验证

`tests/architecture/test_module_boundaries.py` runs AST import checks in CI to block forbidden layer imports, private cross-module imports, and module dependency cycles.
