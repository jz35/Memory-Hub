<div align="center">

<img src="docs/assets/social-preview-070.png" width="100%" alt="Memory Hub — One project. Many agents.">

**Local-first project memory for teams of AI agents.**

Give your coding agents a shared project history. Trace decisions to their sources and hand work from one agent to the next.

[![MIT](https://img.shields.io/badge/license-MIT-13795b)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-356b9a)](pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP-local%20server-6554c0)](docs/README.md)
[![CI](https://github.com/jz35/Memory-Hub/actions/workflows/ci.yml/badge.svg)](https://github.com/jz35/Memory-Hub/actions/workflows/ci.yml)

**English** · [简体中文](README.zh-CN.md)　·　[**Live demo**](https://jz35.github.io/Memory-Hub/)　·　[Try the demo](#demo)　·　[Docs](docs/README.md)　·　[Contribute](CONTRIBUTING.md)

</div>

## Was it five minutes or ten?

You shortened the verification code lifetime from ten minutes to five with one agent. Another changed the code. The rollout is on hold. Did anyone run the tests?

Memory Hub indexes conversations by project on your machine. Open the original messages to see **what changed, who asked for it, and what still needs verification**. A compatible agent can retrieve those same sources through the Model Context Protocol (MCP).

| When you want to… | Use Memory Hub to… |
| --- | --- |
| 🔎 Recover a decision | Search across enabled sources and open the original message or available tool output. |
| 🤝 Switch agents | Leave a handoff with relevant files, open questions and next steps. Track who picked it up. |
| 💻 Switch devices | Pair devices through an optional sync server and select projects individually. |

## v0.7.0 development preview

[![Project workspace preview](docs/assets/workspace-070.png)](https://jz35.github.io/Memory-Hub/demo.html)

Open a project to browse chats, handoffs and its task board. Use the project's `···` menu to connect tools. Change language and appearance in Settings.

This development preview uses synthetic data. Cross-platform validation is pending. See [Releases](https://github.com/jz35/Memory-Hub/releases) for published builds.

[Open interactive demo](https://jz35.github.io/Memory-Hub/demo.html) · [View full resolution](docs/assets/workspace-070.png)

<details>
<summary>Watch the animated tour</summary>

![v0.7.0 preview of chats, handoffs, the task board and settings](docs/assets/workspace-070.gif)

</details>

## Connect your agents

Each project can use multiple agents. Choose which capabilities to enable for each one.

| Goal | Connection |
| --- | --- |
| Collect existing chats | Choose a built-in conversation source. Current integrations include Codex, Claude Code and Cursor. |
| Add another agent | Open the project's `··· → Tools → Add agent`. Configure a JSONL log folder and field mapping. Preview the messages and check visibility and project assignment before enabling collection. Convert other formats to JSONL first. |
| Let an agent search project history | Connect an MCP client to the local Memory Hub server. It can search authorized records even if it doesn't produce logs that Memory Hub can collect. |
| Delegate work | Configure an executor and project permissions separately. Task execution and review are experimental. |

## Start with your own project

1. **Start from source** using the instructions below until desktop packages are available. See [Windows](docs/guide/windows-desktop.md) or [macOS](docs/guide/macos-desktop.md). For browser mode, use the source setup below.
2. **Add a folder.** Enable the conversation sources you want. Check that a known message appears under the correct project.
3. **Connect an agent.** Preview the MCP configuration in project settings before applying it. Reload the client, then ask in a new chat:

> Use Memory Hub to find the latest decision for this project. Cite the original messages. Separate completed changes from tests that still need to run.

<a id="demo"></a>

## Try the two-agent demo

Use a fresh clone and Python 3.11+. The demo reads the [synthetic examples](examples/demo) without changing your agent configuration.

```bash
git clone https://github.com/jz35/Memory-Hub.git
cd Memory-Hub
python -m venv .venv
source .venv/bin/activate  # PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install -e . "setuptools<81"
python scripts/create_demo.py
memory-hub --data-dir .memory-hub-demo serve
```

In a second terminal, activate the same environment from the repository root and run

```bash
memory-hub --data-dir .memory-hub-demo open
```

Search for **验证码**. The Codex source changes the expiry from ten to five minutes. The Cursor reply says the tests have **not run**. To revisit the demo, reuse the directory with `serve` and `open`.

## How it works

```mermaid
flowchart TD
  S["Enabled conversation logs"] --> H["Memory Hub · SQLite + FTS5"]
  H --> U["Desktop / browser"]
  H <--> M["MCP · Agent clients"]
  H <-->|"Optional sync"| R["Your sync server"]
  R <--> D["Paired devices"]
```

Automatic discovery depends on the client version and log format. See the [changelog](CHANGELOG.md) for release details.

**Privacy.** Local collection and search work without sync. Your sync server can read selected records. Agents may send retrieved content and task data to their model providers. Review [data boundaries](SECURITY.md) before enabling either feature.

## Community

[Contributing](CONTRIBUTING.md) · [Report a bug](https://github.com/jz35/Memory-Hub/issues/new/choose) · [Security](SECURITY.md) · [Third-party notices](THIRD_PARTY.md) · [MIT](LICENSE)

Conversation collection and retrieval were inspired by [Memento](https://github.com/ddong8/memento/tree/d73fcc7b7ecce36c19e5d2d5268b5d3853f8bbb2).
