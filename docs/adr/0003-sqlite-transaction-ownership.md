# ADR-0003: SQLite Transaction Ownership · SQLite 事务所有权

- Status: Accepted (v0.8.0 P1)
- Date: 2026-12-24

## Context · 背景

Memory Hub uses one local SQLite database in WAL mode via `Database.transaction()` (`BEGIN IMMEDIATE`, reentrant via `self.depth`, with `after_commit` callbacks). Without clear ownership, multiple layers risk issuing partial writes, double-checking state inconsistently, or mismanaging replay vs optimistic-lock errors.

## Decision · 决策

1. **Application use cases own transaction boundaries** through explicit ports (e.g., `ReviewStorePort.run_in_transaction`), never duplicating business checks outside the transaction.
2. **Idempotent replay precedes optimistic version expiry**: inside the same transaction, verify project/task scope and caller authorization first, then look up existing idempotency keys (`review_id`). Identical retries return the current public view even after `state_version` advances; conflicting payloads fail with `ValueError("review conflict")`.
3. **Single-transaction atomic persistence**: policy verification, conditional `UPDATE ... WHERE id=? AND state_version=?`, review record insert, optional findings evidence write, `collaboration_review_jobs` superseding, and `collaboration_events` append all share one `BEGIN IMMEDIATE` transaction. Any mid-transaction exception rolls back the entire unit.
4. **No cross-module private table writes**: modules write only tables they own; cross-module interaction goes through `public.py` contracts.
5. **Reentrant compatibility**: nested `transaction()` calls (such as `automatic_review.py` charging review time via `lease.finish("done")` inside `authorize`) remain atomic inside the outer transaction, and `ReviewStorePort.load_review_target` re-reads fresh state after `authorize()` completes.
