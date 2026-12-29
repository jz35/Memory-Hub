# Automatic Memory Hooks & Task Checkpoints · 自动记忆 Hook 与任务检查点

[Documentation index / 文档导航](../README.md) · [Security / 安全说明](../../SECURITY.md) · [Release notes / 更新日志](../../CHANGELOG.md)

## Overview · 概述

Prompt-only reminders are easy for coding agents to miss across new chats or tool switches. Memory Hub v0.7.3 combines deterministic client lifecycle hooks with dual-layer task checkpoints (Schema v22), local offline fallback, and existing log collection so an agent starts with the right task context and preserves progress automatically.

仅靠提示词或 Skill 提醒，Agent 在新对话或切换工具时容易遗漏上下文检索与保存。Memory Hub v0.7.3 将确定性客户端生命周期 Hook、双层任务检查点（Schema v22）、本地离线兜底与原有日志采集结合在一起，让新会话自动带入当前任务状态，并自动保留阶段性进展。

| Layer / 层 | Component / 组件 | Role / 职责 |
| --- | --- | --- |
| 1 | `SessionStart` | Injects a compact project overview and active task list when a session opens. / 会话启动时注入精简的项目概况与活跃任务。 |
| 2 | `UserPromptSubmit` | Loads targeted task context matched to the prompt with per-turn deduplication to avoid repeating identical context. / 按提问定向加载任务上下文，并在同一会话内去重，避免重复占用预算。 |
| 3 | `Stop` / MCP `save_checkpoint` | Saves automatic checkpoints (`kind='automatic'`) with zero extra model calls, plus optional structured semantic checkpoints (`kind='semantic'`) via MCP. / 响应结束时自动保存轻量检查点（0 额外模型调用），也可由 Agent 通过 MCP 提交结构化语义检查点。 |
| 4 | Offline spool + log collector | If the local service is stopped, `memory-hub-hook` falls back to cached context and queues events in `<data-dir>/hooks/spool.jsonl` for idempotent replay; log collection remains the safety net. / 本地服务未运行时自动使用缓存降级并将事件写入 `<data-dir>/hooks/spool.jsonl` 等待幂等补传，日志采集继续作为兜底。 |

## Supported Clients · 支持的客户端

| Client / 客户端 | Config file / 配置文件 | Event mapping / 事件映射 | Injection & policy / 注入与策略 |
| --- | --- | --- | --- |
| Codex | `.codex/hooks.json` | `SessionStart` / `UserPromptSubmit` / `Stop` | Injects `hookSpecificOutput.additionalContext`; `strict` may issue a single non-repeating `block` (requires trusting project hooks in `/hooks`). / 注入 `additionalContext`；`strict` 模式在存在未保存变更时最多提示一次（需在 `/hooks` 信任项目 Hook）。 |
| Claude Code | `.claude/settings.json` | `SessionStart` / `UserPromptSubmit` / `Stop` | Injects `hookSpecificOutput.additionalContext`; `strict` may issue a single `block`. / 注入 `additionalContext`；`strict` 模式最多提示一次。 |
| Cursor | `.cursor/hooks.json` | `sessionStart` / `beforeSubmitPrompt` / `afterAgentResponse` | Injects `additional_context` (`beforeSubmitPrompt` includes `continue: true`); always observe-only and never blocks. / 注入 `additional_context`；始终仅观察，不阻塞。 |
| Antigravity | `.agents/hooks.json` (project) / `~/.gemini/config/hooks.json` (global) | `SessionStart` / `PreInvocation` / `Stop` | Outputs protojson `injectSteps` / `decision`; debounces `PreInvocation` when `invocationNum > 0` to avoid duplicate injection; supports Windows directory junctions on top-level global config dirs. / 输出规范 protojson `injectSteps` / `decision`；`invocationNum > 0` 自动防抖避免重复注入，并兼容顶层全局目录联接。 |

**Observed client behavior / 已确认客户端差异**：Interactive Cursor IDE fires all three hooks (`sessionStart`, `beforeSubmitPrompt`, `afterAgentResponse`). Headless `cursor-agent -p` currently fires only `sessionStart` for context injection; conversation writes rely on log collection until the client exposes the remaining hooks in headless mode.

交互式 Cursor IDE 会原生触发全部三项 Hook；无头命令行 `cursor-agent -p` 目前仅触发 `sessionStart` 注入上下文，写入侧由日志采集器兜底。

## Modes · 运行模式

- **`basic`**：Observes hook activity without injecting context or blocking. / 仅记录观察状态，不注入、不阻塞。
- **`auto` (default / 默认)**：Injects project/task context and saves automatic checkpoints on stop without blocking the agent. / 自动注入任务上下文并保存自动检查点，不阻塞流程。
- **`strict`**：On Codex and Claude Code only (when `stop_hook_active=false`), requests one follow-up `save_checkpoint` call if a task has unsaved changes. Cursor stays non-blocking. / 仅对 Codex 与 Claude Code 生效，任务存在未保存变更且非重复触发时，提示补充一次语义检查点；Cursor 始终不阻塞。

## Setup, Preview & Rollback · 启用、预览与回滚

1. Open the project in Memory Hub and go to `··· → Tools → Automatic memory hooks` (`··· → 工具接入 → 自动记忆 Hook`).
2. Choose `basic`, `auto`, or `strict` mode.
3. Click **Preview** for Codex, Claude Code, Cursor, or Antigravity to inspect the exact idempotent JSON patch (global Antigravity hooks are also available under Settings → Global integration).
4. Apply the patch after reviewing it. Existing unrelated client settings are preserved, conflict detection guards manual edits, and you can restore the previous file state cleanly.
5. Check the observed hook activity and latest checkpoint timestamp on the same page.

Desktop installers for Windows, macOS, and Linux bundle the standalone `memory-hub-hook` helper (pure Python stdlib using direct loopback `http.client` with a 250 ms fast connect timeout). Source installs also provide `memory-hub hook` and `memory-hub-hook`.

Windows、macOS 与 Linux 安装包均已内置独立的 `memory-hub-hook` 辅助程序（纯标准库直连回环地址，250 ms 快速连接超时，避免阻塞客户端）；源码安装同时提供 `memory-hub hook` 与 `memory-hub-hook`。

## MCP Task Checkpoint Tools · MCP 检查点工具

| Tool / 工具 | Access / 权限 | Purpose / 用途 |
| --- | --- | --- |
| `list_memory_tasks` | Read-only / 只读 | List tracked memory tasks and checkpoint status for one enabled project. / 列出已启用项目的跟踪任务与检查点状态。 |
| `get_task_context` | Read-only / 只读 | Retrieve token-budgeted context combining the latest semantic and automatic checkpoints. / 在指定 Token 预算内返回融合了语义与自动检查点的任务上下文。 |
| `save_checkpoint` | Controlled write / 受控写入 | Save a structured checkpoint (summary, goal, completed steps, decisions, remaining work, files, evidence references). Controlled by the same `allow_agent_handoff_writes` setting as handoffs. / 保存结构化语义检查点，与交接共用本地写入开关。 |

## Security & Data Boundaries · 安全与数据边界

- `/admin/hooks/*` endpoints require a loopback `Host`, reject browser `Origin` headers, and require the local `admin.token` Bearer credential.
- Injected context is explicitly framed as untrusted historical data and sanitized before storage.
- Hooks are strictly project-scoped, previewed before writing, and reversible. Enabling hooks or saving checkpoints never authorizes code edits, shell commands, or external execution.
- Read-only MCP context retrieved through hooks may enter an agent's model provider context. Review [Security / 安全说明](../../SECURITY.md) and enable only the projects you intend to share.

`/admin/hooks/*` 仅接受回环请求与本地 `admin.token`，拒绝浏览器 `Origin`。注入的上下文始终附带不可信历史数据声明，并在落库前脱敏。启用 Hook 或写入检查点不会授予代码修改或外部执行权限。
