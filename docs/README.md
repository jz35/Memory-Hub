# Memory Hub documentation · 文档导航

[English quick start](../README.md#demo) · [中文快速体验](../README.zh-CN.md#demo) · [Release history / 版本记录](../CHANGELOG.md)

[Third-party software / 第三方组件](../THIRD_PARTY.md) · [Project artwork / 项目封面](assets/social-preview-070.png)

## Choose a path · 按场景阅读

| Goal / 目标 | Guide / 指南 |
| --- | --- |
| Install or upgrade / 安装与更新 | [Windows](guide/windows-desktop.md) · [macOS](guide/macos-desktop.md) |
| Automatic agent hooks / 自动记忆 Hook | [Agent hooks & task checkpoints / Hook 与检查点](guide/agent-hooks.md) |
| Use a browser / 浏览器运行 | [Run from source](../README.md#demo) |
| Pair two devices / 两台设备同步 | [Client settings / 客户端设置](guide/sync-ui.md) |
| Host sync / 部署同步服务 | [HTTPS, backup and recovery / 部署与恢复](guide/sync-deployment.md) |
| Review privacy / 隐私与授权 | [Security / 安全说明](../SECURITY.md) |
| Develop locally / 开发与测试 | [Contributing / 贡献指南](../CONTRIBUTING.md) |

The desktop and protocol references below are primarily in Chinese. For local use, no sync server is required.

## Architecture · 架构

1. [Ingestion](../src/memory_hub/ingestion) reads enabled sources and tracks offsets. The [store](../src/memory_hub/storage) keeps messages, source references and a full-text index.
2. [Retrieval](../src/memory_hub/retrieval) supports project search. The [API](../src/memory_hub/api) exposes the local interface and MCP tools. [Desktop](../src/memory_hub/desktop) wraps the [web UI](../frontend/src).
3. [Integrations](../src/memory_hub/integrations) coordinate handoffs, deterministic `memory-hub-hook` lifecycle hooks (with dual-layer task checkpoints), and supported runners. A project policy defines the allowed scope. Enabling conversation collection or hooks alone does not authorize edits.
4. Optional sync connects a [client](../src/memory_hub/sync) and a [server](../src/memory_hub/sync_server). Review the data boundary before pairing.

采集器按来源记录读取进度，SQLite 保存消息、来源线索与全文索引。桌面界面和 MCP 共用本地服务。任务执行需要独立授权，跨设备同步按项目开启。

### Architecture decisions & reports · 架构决策与工程报告

[ADR-0001 Module boundaries / 模块边界](adr/0001-module-boundaries.md) · [ADR-0002 Unified adapter contract / 统一适配器契约](adr/0002-unified-agent-adapter-contract.md) · [ADR-0003 SQLite transaction ownership / 事务所有权](adr/0003-sqlite-transaction-ownership.md) · [Declarative JSONL example / 声明式 JSONL 示例](../examples/custom-agent-jsonl.json) · [v0.8.0 acceptance report / v0.8.0 验收报告](releases/release-0.8.0.md)

[50-case recall & takeover eval / 50 条召回与接管评测](reports/eval-50-cases.md) · [Scale-L (1M) soak report / 百万级挂机压测报告](reports/scale-l-soak-report.md) · [Architecture & fault postmortem / 架构决策与真实故障复盘](reports/architecture-and-postmortem.md)

### Sync protocol · 同步协议

[Identity / 身份](protocol/sync-identity.md) · [Local storage / 本地存储](protocol/sync-local-store.md) · [Client / 客户端](protocol/sync-client.md) · [Server / 服务端](protocol/sync-server.md)
