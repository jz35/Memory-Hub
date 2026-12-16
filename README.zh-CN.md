<div align="center">

<img src="docs/assets/social-preview-070.png" width="100%" alt="Memory Hub — One project. Many agents.">

**为 Codex、Claude Code 和 Cursor 共享本地项目记忆。**

搜索历史对话，回到原文核对决策，把下一步交给另一个 Agent。

[![MIT](https://img.shields.io/badge/license-MIT-13795b)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-356b9a)](pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP-local%20server-6554c0)](docs/README.md)
[![CI](https://github.com/jz35/Memory-Hub/actions/workflows/ci.yml/badge.svg)](https://github.com/jz35/Memory-Hub/actions/workflows/ci.yml)

[English](README.md) · **简体中文**　·　[**在线体验**](https://jz35.github.io/Memory-Hub/)　·　[体验演示](#demo)　·　[文档](docs/README.md)　·　[参与贡献](CONTRIBUTING.md)

</div>

## 验证码到底是 5 分钟，还是 10 分钟？

你在 Codex 里把验证码有效期定为 10 分钟，后来又改成 5 分钟，并要求先别上线。Cursor 说代码已经改了。测试跑过了吗？

Memory Hub 在本机按项目整理各个助手的对话。打开原文，就能核对**需求改了什么、谁提出的、还有哪些结果没验证**。支持模型上下文协议（MCP）的助手也能检索同一批记录。

| 你想做什么 | Memory Hub 怎么帮你 |
| --- | --- |
| 🔎 找回决策 | 跨来源搜索，打开原始消息和已有的工具输出。 |
| 🤝 切换助手 | 交接相关文件、待确认问题和下一步操作，查看接手状态。 |
| 💻 切换设备 | 通过可选的同步服务配对设备，逐个选择要同步的项目。 |

## v0.7.0 开发预览

![v0.7.0 项目对话、交接、协作看板和设置演示](docs/assets/workspace-070.gif)

在项目里查看对话、交接和协作看板。通过项目旁的 `···` 管理工具接入，在设置里切换中英文和主题。

演示来自开发版，使用合成数据。跨平台验收尚未完成，已发布版本请以 [Releases](https://github.com/jz35/Memory-Hub/releases) 为准。

[查看静态截图](docs/assets/workspace-070.png)

## 接入自己的项目

1. 桌面安装包发布前，请先按下方说明从源码运行。参阅 [Windows](docs/guide/windows-desktop.md) 或 [macOS](docs/guide/macos-desktop.md) 安装指南。浏览器模式可按下方源码步骤启动。
2. 添加项目目录，选择要采集的会话来源。打开一条熟悉的消息，确认它归入了正确的项目。
3. 在项目设置中预览并应用 MCP 配置。重新加载客户端，在新对话里提问：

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

搜索 **验证码**。Codex 原文把有效期从 10 分钟改为 5 分钟，Cursor 的回复明确写着**尚未运行测试**。再次体验时直接复用该目录，运行 `serve` 和 `open`。

## 工作方式

```mermaid
flowchart TD
  S["已启用的会话来源"] --> H["Memory Hub · SQLite + FTS5"]
  H --> U["桌面端 / 浏览器"]
  H <--> M["MCP · Agent 客户端"]
  H <-->|"可选同步"| R["自建同步服务"]
  R <--> D["已配对设备"]
```

**兼容性。** 项目内置 Codex、Cursor 和 Claude Code 会话接入。自动发现取决于客户端版本和本地日志格式。MCP 检索和任务执行需分别配置。0.7 开发分支增加了实验性的任务执行与审查，已发布功能见[更新日志](CHANGELOG.md)。

**隐私。** 本地采集和搜索无需开启同步。同步服务器可以读取选中的记录。Agent 可能将检索到的内容和任务数据发送给模型提供商。启用前请阅读[数据边界说明](SECURITY.md)。

## 社区

[贡献指南](CONTRIBUTING.md) · [报告缺陷](https://github.com/jz35/Memory-Hub/issues/new/choose) · [安全报告](SECURITY.md) · [第三方许可](THIRD_PARTY.md) · [MIT](LICENSE)

会话采集与检索设计受到 [Memento](https://github.com/ddong8/memento/tree/d73fcc7b7ecce36c19e5d2d5268b5d3853f8bbb2) 的启发。
