# 架构决策与真实故障复盘 · Architecture Decisions & Real Fault Postmortem

记录 Memory Hub 在 v0.8.0–v0.8.1 演进中落地的四项核心架构决策、六起真实故障的根因与防线，以及对应的左移（Shift-Left）CI 门禁。

---

## 一、核心架构决策

### 1. 模块化单体 + AST 边界检查（而非微服务）
- **背景**：本地桌面工具要求单进程启动、零外部依赖、单文件 SQLite 备份与离线可用。
- **决策**：保留单体进程与 SQLite（[ADR-0001](../adr/0001-module-boundaries.md)、[ADR-0003](../adr/0003-sqlite-transaction-ownership.md)），将新增业务收口到 `src/memory_hub/modules/<context>/{domain,application,infrastructure,public.py}`。
- **收益**：跨模块强制只通过 `public.py` 通信，`domain/` 零 SQLite/Web/MCP 依赖，用 CI 静态 AST 检查替代昂贵的进程间契约成本。

### 2. 统一五维能力 Agent Adapter 注册表
- **背景**：早期 `Collector` 与各 Runner 分散在多个模块，新增 Antigravity 时出现了双路径漂移。
- **决策**：在 `modules/agents/` 定义 `UnifiedAgentAdapter` 与 `AgentRegistry`（[ADR-0002](../adr/0002-unified-agent-adapter-contract.md)），拆分 `capture` / `recall` / `handoff` / `execute` / `review` 五维能力，有效能力取「适配器声明 ∩ 设备可用 ∩ 用户授权」交集。`Collector` 运行时统一经 `_sync_via_adapter` 调度 Codex、Claude Code、Cursor、Antigravity 与自定义 JSONL，并保留 `use_adapter_registry=false` 回退开关。
- **收益**：删除了重复的 `_sync_antigravity` 分支，新来源接入无需改写采集主循环。

### 3. 共享监听 + 有界 `TargetedScheduler` + FTS5 CTE 优化（数据驱动，拒绝过早重写）
- **背景**：单文件追加曾触发全目录枚举（S 集 P50 `191.61 ms`），而 FTS5 温查询达 `20.75 ms`。
- **决策**：用 `watchfiles` 保留变更路径，经有界 `TargetedScheduler`（队列字节上限、路径合并、同源串行、溢出补扫）定向增量读取；在 `retrieval/` 使用 `WITH hit AS MATERIALIZED ... CROSS JOIN messages` 固定 FTS5 驱动顺序，而非盲目引入 Rust 原生重写。
- **收益**：S 集追加降至 P50 `9.13 ms`（21×），FTS5 降至 `~1.6 ms`（13×），且单文件追加实现 `0` 目录枚举。

### 4. 四层连续性架构 + 结构化交接转正默认
- **背景**：纯 Skill 提示触发不稳定，自由文本 `G3` 交接容易混入过期事实与未验证假设。
- **决策**：采用「Skill/MCP + 确定性 Lifecycle Hooks + 纯标准库 `memory-hub-hook` + 日志采集兜底」四层架构，并在 v0.8.1 将 `structured_v1`（Schema v23）转正为默认（`structured_handoff_enabled = true`）。写入时自动物化结构化记录，读取时附带不可信历史声明、工作区漂移 `[STALE]` 标记与遗漏项查询提示；同时保留 `structured_handoff_enabled = false` 回退到旧 `G3`。

---

## 二、真实故障复盘

### 故障 1：阅读器点击「继续读取原文」无法刷新（`e76f455`）
- **现象**：部分会话有大量 `tool` 消息时，前端点击「继续读取原文」后页面无新增内容，且偶发加载按钮消失。
- **根因**：后端分页按全角色返回，整页都是被 UI 隐藏的 `tool` 行导致空页；同时 `content_version` 自动刷新与追加分页共享同一个世代计数器，触发竞态丢包，且硬编码了 40 页重载上限。
- **修复**：`read_conversation` 与 `/api/ui/messages` 新增可选 `roles=user,assistant` 过滤；前端拆分 `readerSession` / `readerAppend` 世代计数器；移除 40 页硬上限并补齐空态/加载态反馈。
- **长期防线**：在 50 条评测套件 `R21`/`R22` 固化密闭 `tool` 行下的角色过滤分页断言，确保 `noise_contamination_rate = 0.0%`。

### 故障 2：Windows 全局配置目录 Junction 被安全边界误拦（`2cb6a88`）
- **现象**：用户将 `~/.gemini` 通过目录联接（Junction）迁移至 `D:\MovedFromC\dot-gemini` 后，写入全局 Antigravity 配置被拒。
- **根因**：路径边界检查对顶层用户配置目录的符号链接/Junction 与嵌套目录逃逸一视同仁。
- **修复**：`IntegrationManager.checked_path(..., allow_top_dir_redirect=True)` 放行全局配置的顶层用户目录重定向，但对项目级配置和任何嵌套越界路径继续严格拒绝。
- **长期防线**：单元测试同时覆盖合法顶层重定向放行与嵌套 symlink/junction 逃逸拦截。

### 故障 3：Windows 回环 Hook 出现 1.3–2.6 秒高延迟
- **现象**：`SessionStart` / `UserPromptSubmit` / `Stop` 在本地回环调用时 P95 高达 `1342–2617 ms`。
- **根因**：Python `urllib.request` 在 Windows 上默认触发系统代理探测，导致回环请求出现秒级阻塞。
- **修复**：`memory-hub-hook` 改为直连 `http.client`（250 ms 快速连接超时）并配合本地 `spool.jsonl` 离线缓存队列。
- **长期防线**：P95 降至 `135–273 ms`（离线 `SessionStart` `358.6 ms`），并保留 Phase 2 延迟回归基准。

### 故障 4：SQLite FTS5 查询计划反转
- **现象**：消息量上升后，`search_context` 延迟退化到 20 ms 以上。
- **根因**：SQLite 优化器先扫描 `messages` 再回查 `message_fts`，未能从高选择性的倒排索引驱动连接。
- **修复**：改写为 `WITH hit AS MATERIALIZED (...) SELECT ... FROM hit CROSS JOIN messages m ON m.id=hit.message_id`，强制先扫 FTS5。
- **长期防线**：新增 `test_fts5_search_query_plan_drives_from_hit_cte`，在 CI 直接解析 `EXPLAIN QUERY PLAN` 锁定扫描顺序。

### 故障 5：Antigravity 双轨日志重复与子代理失联（`142273c`）
- **现象**：同时存在 `transcript.jsonl` 与 `transcript_full.jsonl` 时消息重复入库，且被截断步骤与子代理归属缺失。
- **根因**：采集器最初未声明同目录互斥规则，也未关联只读 `conversation_summaries.db`。
- **修复**：在 `WatchSpec` 增加 `exclude_if_sibling=(("transcript_full.jsonl", "transcript.jsonl"),)` 消除双轨重复；截断步骤按 `step_index` 回查 `transcript_full.jsonl`；只读打开 `conversation_summaries.db` 恢复工作区候选路径与 `parent_conversation_id`。
- **长期防线**：固化端到端验收测试 `test_antigravity_acceptance.py` 与 `test_module_boundaries.py`。

### 故障 6：跨端 Hook 集成陷阱（Codex 引号、否定句误路由、Cursor `-p` 限制）
- **现象**：Windows Codex Hook 执行失败；提示词出现「不要混入 X」反而命中任务 X；无头 `cursor-agent -p` 模式下未写入检查点。
- **根因**：PowerShell 命令参数引号转义差异；路由词匹配未排除否定上下文；Cursor 无头 CLI 不触发 `beforeSubmitPrompt` / `afterAgentResponse`。
- **修复**：修复 `_format_hook_arg` 转义与否定句过滤；明确记录 Cursor 无头模式限制，写入侧依赖第四层日志采集器兜底（Cursor IDE UI 三项 Hook 全链路已通过）。
- **长期防线**：在真实 CLI 与 IDE 验收矩阵中严格区分「合成测试 / 无头 CLI / 交互式 UI」三类证据，禁止混报。

---

## 三、沉淀的 Shift-Left 门禁清单

| 门禁 | 实现位置 | 拦截目标 |
| --- | --- | --- |
| 模块边界与无环依赖 | [test_module_boundaries.py](../../tests/architecture/test_module_boundaries.py) | 禁止 `domain/` 与 `application/` 反向导入、禁止跨模块私有引用 |
| 代码量与零桩检查 | [test_shift_left_gates.py](../../tests/architecture/test_shift_left_gates.py) | 单文件行数预算（核心 450 / 基础设施 650）、禁止空桩/`TODO`/`FIXME`/个人路径 |
| FTS5 执行计划锁定 | [test_shift_left_gates.py](../../tests/architecture/test_shift_left_gates.py) | 校验 `EXPLAIN QUERY PLAN` 始终由 `hit` CTE 先行 |
| 三开关回退演练 | [test_v080_rollback_and_perf_gates.py](../../tests/acceptance/test_v080_rollback_and_perf_gates.py) | 验证 `targeted_scheduling`、`use_adapter_registry`、`structured_handoff_enabled` 独立回退及 v22→v23 备份 |
| 50 条召回与接管门禁 | [test_v081_eval_suite.py](../../tests/acceptance/test_v081_eval_suite.py) | 零跨项目泄漏、零角色噪音污染、100% 漂移/约束/隔离校验 |
| 公开文档链接校验 | [check_public_docs.py](../../scripts/check_public_docs.py) | 校验 Git 索引内相对链接与中英文 README 资源一致 |
