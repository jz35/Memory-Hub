# Changelog · 更新日志

User-facing changes by release. See [all releases](https://github.com/jz35/Memory-Hub/releases) for downloads and checksums where provided.

## Unreleased (v0.8.1)

- Promoted structured handoffs (`structured_v1`, Schema v23) to **default** (`structured_handoff_enabled = true`, with backward-compatible `structured_handoff_experimental` alias). `create_handoff` now auto-materializes structured records transactionally, `get_handoff` and `GET /api/ui/handoffs` include structured payloads by default, and pre-v0.8.1 rows synthesize on read without mutating the database. Disable via `structured_handoff_enabled = false` to restore legacy `G3`.
- Unified all built-in and custom JSONL agents (`codex`, `claude`, `cursor`, `antigravity`, `custom_spec`) through `AgentRegistry` (`UnifiedAgentAdapter` bundling `capture` / `recall` / `handoff` / `execute` / `review`) and a single `Collector._sync_via_adapter` path, removing the duplicate `_sync_antigravity` branch. Added rollback flag `use_adapter_registry = false`.
- Added deterministic 50-case offline recall & takeover evaluation harness (`scripts/v081_eval_50_cases.py`, `tests/acceptance/test_v081_eval_suite.py`), Scale-L 1M-message & 5-minute idle soak benchmark (`scripts/v081_scale_l_soak.py`), and published [50-case eval](docs/reports/eval-50-cases.md), [Scale-L 1M soak](docs/reports/scale-l-soak-report.md), and [architecture & fault postmortem](docs/reports/architecture-and-postmortem.md) reports.

- 将结构化交接（`structured_v1`，Schema v23）**转正为默认**（`structured_handoff_enabled = true`，保留兼容别名 `structured_handoff_experimental`）。`create_handoff` 在同事务内自动物化结构化记录，`get_handoff` / `GET /api/ui/handoffs` 默认返回结构化载荷，旧版无结构化行的记录读取时按需只读合成；设置 `structured_handoff_enabled = false` 可随时回退到旧版 `G3`。
- 将全部内置与自定义 JSONL Agent（`codex`、`claude`、`cursor`、`antigravity`、`custom_spec`）统一收口至 `AgentRegistry`（`UnifiedAgentAdapter` 聚合五维能力）与单一 `Collector._sync_via_adapter` 路径，移除重复的 `_sync_antigravity` 分支，并提供 `use_adapter_registry = false` 回退开关。
- 新增 50 条离线召回与接管评测套件（`scripts/v081_eval_50_cases.py`、`tests/acceptance/test_v081_eval_suite.py`）与 Scale-L 百万级 5 分钟挂机压测脚本（`scripts/v081_scale_l_soak.py`），发布 [50 条评测报告](docs/reports/eval-50-cases.md)、[百万级挂机压测报告](docs/reports/scale-l-soak-report.md)与[架构决策与真实故障复盘](docs/reports/architecture-and-postmortem.md)。

## [0.8.0](docs/releases/release-0.8.0.md) · 2026-12-29

- Achieved **13–21× faster** hot paths on Scale-S (single-file append P50 `191.6 → 9.13 ms`, P95 `214.5 → 10.93 ms`, FTS5 search `20.75 → ~1.6 ms`, zero directory scans on targeted append) and Scale-M append P95 `20.58 ms` (100,000 messages, 24× under the 500 ms target). Cold import improved `4.0×` (`21.09 → 5.26 s`, retaining full `jieba` CJK search and per-file crash-safe checkpoints).
- Redesigned the desktop & web frontend with a **v4 editorial Markdown reader** and true semantic dark mode (`light-dark()`), unified monochrome/editorial chrome, sticky prompt outline, refined code blocks, and KaTeX math rendering.
- Promoted **Antigravity** to a first-class built-in integration (`experimental=False`) covering real `transcript.jsonl` + `transcript_full.jsonl` truncation recovery, read-only `conversation_summaries.db` workspace & subagent lineage correlation, global MCP (`mcp_config.json`, including 0-byte empty files), Recall Skill, lifecycle hooks (`SessionStart` / `PreInvocation` debounce / `Stop`), and handoffs.
- Fixed "Load more messages" ("继续读取原文") stalls by adding optional `roles` filtering to `read_conversation` / `/api/ui/messages` (UI requests `user,assistant`, eliminating hidden `tool`-only empty pages and trailing ghost buttons), isolating `content_version` background refreshes from in-flight pagination, removing the 40-page reload cap, and adding explicit loading/empty states.
- Fixed global integration checks (`checked_path`) to allow redirected top-level user config directories (such as Windows directory junctions like `~/.gemini → D:\MovedFromC\dot-gemini`) while keeping strict confinement for project-level configs and rejecting nested escapes.
- Added modular monolith bounded contexts (`collaboration`, `agents`, `handoff`), unified 5-capability Agent Adapter registry with declarative JSONL config example, device-level source onboarding/revocation API, experimental Schema v23 structured handoffs (`structured_handoff_experimental=false` default), and shift-left CI gates.

- 关键热路径实现 **13–21× 提速**：Scale-S 单文件追加 P50 `191.6 → 9.13 ms`、P95 `214.5 → 10.93 ms`、FTS5 搜索 `20.75 → ~1.6 ms`（定向追加 0 次全目录枚举）；Scale-M（10 万条消息）追加 P95 仅 `20.58 ms`。冷导入提速 `4.0×`（`21.09 → 5.26 s`，保留完整 `jieba` 中文分词与逐文件崩溃恢复事务）。
- 重构桌面与网页前端为 **v4 编辑风格 Markdown 阅读器**，引入语义化暗色模式（`light-dark()`）、对话目录大纲、优化的代码块与 KaTeX 公式渲染。
- **Antigravity 正式升为一等内置接入**（`experimental=False`）：支持真实 `transcript.jsonl` 采集与 `transcript_full.jsonl` 截断恢复、`conversation_summaries.db` 只读工作区/子会话关联、全局 MCP（兼容 0 字节 `mcp_config.json`）、Recall Skill、生命周期 Hook（`SessionStart` / `PreInvocation` 防抖 / `Stop`）与跨工具交接。
- 修复“继续读取原文”无法刷新的问题：为 `read_conversation` 与 `/api/ui/messages` 增加可选 `roles` 过滤（阅读器请求 `user,assistant`，消除纯 `tool` 空刷页与尾部幽灵按钮），修复后台 `content_version` 轮询取消在途翻页与 40 页回退上限，并补齐加载态与纯 `tool` 会话空状态文案。
- 修复全局客户端配置路径校验：允许顶层用户配置目录通过目录联接/符号链接重定向（如 Windows `~/.gemini → D:\MovedFromC\dot-gemini`），同时保持项目级与嵌套路径的严格逃逸拦截。
- 完成模块化单体限界上下文（`collaboration`、`agents`、`handoff`）、统一五维能力 Agent Adapter 注册表与声明式 JSONL 示例、设备级日志来源接入/吊销接口、实验性 Schema v23 结构化交接（默认关闭）及左移 CI 门禁。

## [0.7.3](https://github.com/jz35/Memory-Hub/releases/tag/v0.7.3) · 2026-12-21

- Deterministic lifecycle hooks (`memory-hub hook` / bundled cross-platform `memory-hub-hook`) with dual-layer task checkpoints (Schema v22), MCP `list_memory_tasks` / `get_task_context` / `save_checkpoint`, direct loopback transport with fast timeout, and offline spool/cache resilience.
- Project-scoped hook preview, apply and restore for Codex, Claude Code and Cursor, with `basic` / `auto` / `strict` modes and observed activity on the Tools page.
- Source controls operate independently. The task center shows import progress and supports pausing and resuming sources.
- Changing watched folders no longer stops subsequent scans. Manual scans return a short result, source diagnostics are paginated, and the Tools page shows pending files and skipped history.
- Codex discovery prioritizes known project paths and shares validated log headers across projects. New sources for automatically discovered projects respect the configured history setting; existing skipped history remains opt-in.
- The conversation reader renders Markdown for both speakers, with an outline and saved reading positions.
- Added explicit Pydantic parameter bounds and descriptions to MCP `search_context` and `read_conversation` schemas, and fixed browser reader acceptance under strict CSP.

- 新增确定性生命周期 Hook（`memory-hub hook` / 三端安装包内置 `memory-hub-hook`）与双层任务检查点（Schema v22），提供 MCP `list_memory_tasks` / `get_task_context` / `save_checkpoint` 工具、直连回环快速传输与离线队列/缓存降级。
- 支持 Codex、Claude Code 和 Cursor 的项目级 Hook 预览、应用与回滚，并在「工具接入」页提供 `basic` / `auto` / `strict` 模式切换与触发状态展示。
- 工具接入按数据源独立操作，任务中心支持查看导入进度、暂停和恢复采集；切换监听目录后采集与手动补扫可继续运行。
- 手动补扫返回简短结果，采集诊断分页显示，工具接入页展示待处理文件和未补录历史数量。
- Codex 优先检查已知项目日志并在项目间复用已校验日志头；自动发现项目新增来源沿用历史导入设置，已跳过历史仍需手动补录。
- 对话阅读区支持用户及 Agent 消息的 Markdown 渲染、对话目录和阅读位置记忆。
- 为 MCP `search_context` 与 `read_conversation` 补充显式 Pydantic 参数范围约束与字段说明，并修复严格 CSP 下的阅读器浏览器验收测试。

## [0.7.2](https://github.com/jz35/Memory-Hub/releases/tag/v0.7.2) · 2026-12-17

- macOS and Windows now ask before interrupting active Agent work. Cancel to keep tasks running. Confirm to stop collection, sync and long MCP waits before closing the database.
- Desktop notifications no longer hold up shutdown. Slow exits show progress and record timing details in `logs/desktop.log`.
- macOS dropdowns now use consistent borders, rounded corners and a single arrow across the app.

- macOS 和 Windows 退出前会询问是否中断运行中的 Agent 任务。取消后任务继续运行，确认后应用停止采集、同步和 MCP 长时间等待，再关闭数据库。
- 退出时会中止仍在发送的桌面通知。退出较慢时显示进度，并在 `logs/desktop.log` 中记录各阶段耗时。
- macOS 各页面的下拉框统一使用细边框、圆角和单个下箭头。

## [0.7.1](https://github.com/jz35/Memory-Hub/releases/tag/v0.7.1) · 2026-12-16

- Use the folded M for the Windows executable, shortcuts and tray, both macOS builds and the Linux launcher. Windows now includes icons up to 256 px.
- Windows 程序、快捷方式和托盘、两个架构的 macOS 应用及 Linux 启动器统一使用折页 M 图标。Windows 图标最高支持 256 像素。

## [0.7.0](https://github.com/jz35/Memory-Hub/releases/tag/v0.7.0) · 2026-12-16

- Project-level chats, handoffs and task boards, English and Chinese settings, and per-source controls for custom agents.
- 新增项目对话、交接与协作看板，中英文设置和自定义 Agent 采集管理。

- Experimental project-scoped tasks, execution policies, managed file changes, review and single-level delegation.
- Synthetic connectivity checks for custom CLI and HTTPS chat adapters. These checks alone grant no project access.
- Bilingual quick start, MIT license and contribution guides.

实验功能包括按项目授权的任务执行与审查、单层委派，以及自定义适配器连通性自检。正式安装包的功能以对应版本为准。

## 0.6.0 · 2026-12-05

- Discover Claude Code conversations during project setup.
- Track handoff status in the desktop interface.
- Improve macOS folder selection and background collection.

新增 Claude Code 会话发现与交接状态跟踪，改进 macOS 目录选择和后台采集。

## [0.5.0](docs/releases/release-0.5.0.md)

- Refreshed the desktop workspace and added background read-only delegation with recorded Git context.

更新桌面工作区，支持后台只读委派和 Git 上下文记录。

## Earlier releases

[0.4.0](docs/releases/release-0.4.0.md) · [0.3.0](https://github.com/jz35/Memory-Hub/releases/tag/v0.3.0) · [0.2.1](docs/releases/release-0.2.1.md)
