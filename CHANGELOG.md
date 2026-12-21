# Changelog · 更新日志

User-facing changes by release. See [all releases](https://github.com/jz35/Memory-Hub/releases) for downloads and checksums where provided.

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
