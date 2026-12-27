<p align="center"><img src="docs/assets/memory-hub.png" width="310" alt="Memory Hub"></p>

**让不同的编程 Agent 接着上次的进度工作。项目记忆保存在本机。**

[**▶ 立即体验**](https://jz35.github.io/Memory-Hub/demo.html)　·　[下载安装包](https://jz35.github.io/Memory-Hub/#downloads)　·　[高清原图](docs/assets/workspace-070.png)　·　[English](README.md)

[![搜索、交接、验证和审查演示](docs/assets/memory-hub-tour.gif)](https://jz35.github.io/Memory-Hub/demo.html)

**试一试**　点击上图，搜索 `verification code`，查看有效期为什么从 10 分钟改成 5 分钟。打开 **Handoffs**，找出谁接手了第 300 秒的边界测试。

[查看交接](docs/assets/handoffs.png) · [查看协作看板](docs/assets/board.png) · 合成数据，无需登录。

[![MIT](https://img.shields.io/badge/license-MIT-13795b)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-356b9a)](pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP-local%20server-6554c0)](docs/README.md)
[![CI](https://github.com/jz35/Memory-Hub/actions/workflows/ci.yml/badge.svg)](https://github.com/jz35/Memory-Hub/actions/workflows/ci.yml)

[本地演示](#demo) · [文档](docs/README.md) · [参与贡献](CONTRIBUTING.md)

## 一次交接，三个 Agent

![三个机器人共享同一张项目记忆卡片](docs/assets/shared-memory.png)

Codex 把验证码有效期改为 5 分钟，留下了一个问题：第 300 秒还能通过验证吗？Cursor 补测了第 299、300、301 秒，确认从第 300 秒起拒绝验证。Claude Code 在审查时又发现，两个并发请求可能会重复使用同一个验证码。

在 Memory Hub 里，你能打开每一步的原始对话，核对哪些测试已经通过、哪些问题还需要解决。

| 你想做什么 | Memory Hub 怎么帮你 |
| --- | --- |
| 🔎 找回决策 | 跨来源搜索，打开原始消息和已有的工具输出。 |
| 🤝 切换助手 | 交接相关文件、待确认问题和下一步操作，查看接手状态。 |
| 💻 切换设备 | 通过可选的同步服务配对设备，逐个选择要同步的项目。 |

在项目里查看对话、交接和协作看板。通过项目旁的 `···` 管理工具接入，在设置里切换中英文和主题。

## 如何接入你的 Agent

同一个项目可以连接多个 Agent。你可以按需分别开启会话采集、记忆检索和任务执行。

| 想做什么 | 如何接入 |
| --- | --- |
| 收集已有对话 | 选择内置会话来源。目前包括 Codex、Claude Code 和 Cursor。 |
| 接入其他 Agent | 在项目的 `··· → 工具接入 → 添加 Agent` 中配置 JSONL 日志目录和字段映射。预览消息，确认可见内容和项目归属后启用。其他日志格式需要先转换。 |
| 让 Agent 查阅项目历史 | 为支持 MCP 的客户端配置 Memory Hub 本地服务。客户端无需提供可采集的日志就能检索已授权的记录。 |
| 自动延续跨会话上下文 | 在项目中预览并启用 Codex、Claude Code 和 Cursor 的[生命周期 Hook](docs/guide/agent-hooks.md)，配合双层任务检查点与离线队列自动恢复进度。 |
| 把任务交给另一个 Agent | 单独配置执行器和项目权限。任务执行与审查仍处于实验阶段。 |

## 下载 v0.7.3（当前最新桌面安装包）

v0.8.0 源码阶段进展（定向追加与 FTS5 搜索提速 13–21×、设备级来源接入与五维能力状态界面、实验性 Antigravity 采集与结构化交接）详见 [v0.8.0 验收报告](docs/releases/release-0.8.0.md)。下方桌面安装包仍为 v0.7.3，待 v0.8.0 安装包构建发布后更新。

[Windows x64](https://github.com/jz35/Memory-Hub/releases/download/v0.7.3/MemoryHub-Windows-x64.zip) · [macOS Apple Silicon](https://github.com/jz35/Memory-Hub/releases/download/v0.7.3/MemoryHub-macOS-arm64.zip) · [macOS Intel](https://github.com/jz35/Memory-Hub/releases/download/v0.7.3/MemoryHub-macOS-x86_64.zip) · [Linux amd64 (.deb)](https://github.com/jz35/Memory-Hub/releases/download/v0.7.3/MemoryHub-v0.7.3-Linux-amd64.deb)

安装前请核对 [Release 中的 SHA-256 校验文件](https://github.com/jz35/Memory-Hub/releases/tag/v0.7.3)。所有桌面安装包均已内置 `memory-hub-hook` 辅助程序。Linux 包在 Ubuntu 24.04 上验证。

## 接入自己的项目

1. 安装适合当前系统的版本。参阅 [Windows](docs/guide/windows-desktop.md) 或 [macOS](docs/guide/macos-desktop.md) 安装指南。浏览器模式可按下方源码步骤启动。
2. 添加项目目录，选择要采集的会话来源。打开一条熟悉的消息，确认它归入了正确的项目。
3. 在项目设置中预览并应用 MCP 配置，也可在 `··· → 工具接入` 中按需启用[自动记忆 Hook](docs/guide/agent-hooks.md) 自动带入活跃任务上下文。重新加载客户端，在新对话里提问：

> 用 Memory Hub 找出这个项目最近一次决策，引用原始消息，并把已完成的修改和仍需运行的测试分开列出。

<a id="demo"></a>

## 体验双 Agent 演示

使用新克隆的仓库和 Python 3.11+。演示读取[合成会话](examples/demo)，不会修改你的 Agent 配置。

```bash
git clone https://github.com/jz35/Memory-Hub.git
cd Memory-Hub
python -m venv .venv
source .venv/bin/activate  # PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install -e . "setuptools<81"
python scripts/create_demo.py
memory-hub --data-dir .memory-hub-demo serve
```

在另一个终端进入仓库根目录，激活同一虚拟环境，然后运行

```bash
memory-hub --data-dir .memory-hub-demo open
```

搜索 **verification code**。Codex 原文把有效期从 10 分钟改为 5 分钟，Cursor 的回复明确写着**尚未运行测试**。再次体验时直接复用该目录，运行 `serve` 和 `open`。

## 工作方式

```mermaid
flowchart TD
  S["已启用的会话来源"] --> H["Memory Hub · SQLite + FTS5"]
  H --> U["桌面端 / 浏览器"]
  H <--> M["MCP · Agent 客户端"]
  H <-->|"可选同步"| R["自建同步服务"]
  R <--> D["已配对设备"]
```

自动发现取决于客户端版本和日志格式。各版本的功能见[更新日志](CHANGELOG.md)。

**隐私。** 本地采集和搜索无需开启同步。同步服务器可以读取选中的记录。Agent 可能将检索到的内容和任务数据发送给模型提供商。启用前请阅读[数据边界说明](SECURITY.md)。

## 社区

[贡献指南](CONTRIBUTING.md) · [报告缺陷](https://github.com/jz35/Memory-Hub/issues/new/choose) · [安全报告](SECURITY.md) · [第三方许可](THIRD_PARTY.md) · [MIT](LICENSE)
