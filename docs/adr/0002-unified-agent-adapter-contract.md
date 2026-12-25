# ADR-0002: Unified Agent Adapter Contract · 统一 Agent 适配器契约

- Status: Accepted (design baseline for v0.8.0 P2)
- Date: 2026-12-24

## Context · 背景

Built-in log collectors (Codex, Claude Code, Cursor), declarative JSONL custom sources, hooks, and task runners currently describe agent support through separate paths.

## Decision · 决策

1. Assign each agent class a stable `agent_id`, keeping device installation instances and log sources distinct.
2. Split capabilities into five independent dimensions: `capture`, `recall`, `handoff`, `execute`, and `review`.
   - Effective capability = `adapter_supported ∩ device_available ∩ user_authorized`.
   - Missing capabilities default to disabled. Execution always re-checks project and file scope immediately before running.
3. Read-only sources never have to implement `execute` or `review`. Discovery never edits client configs or infers authorization from archived messages.
4. Collection batch contract (`Source`, `SessionRef`, `ProjectHint`, `WatchSpec`, `ReadBatch`, `Checkpoint`):
   - A batch returns ordered events, a candidate cursor, and `has_more`. Cursors advance **only** after durable persistence succeeds.
   - Events keep source identity, native session/event IDs, source order, nullable timestamp, role, kind, content, and evidence references. Missing native IDs fall back to `(source, generation, record_offset, line_index)`, never message text alone.
5. Custom JSONL sources stay strictly declarative (precompiled selectors, field/role maps, size limits); arbitrary scripts, shell commands, and dynamic expressions are forbidden. See [examples/custom-agent-jsonl.json](../../examples/custom-agent-jsonl.json).
