<p align="center"><img src="docs/assets/memory-hub.png" width="310" alt="Memory Hub"></p>

**Shared project memory for coding agents, stored on your machine.**

[**▶ Try the live demo**](https://jz35.github.io/Memory-Hub/demo.html)　·　[Downloads](https://jz35.github.io/Memory-Hub/#downloads)　·　[Full resolution](docs/assets/workspace-070.png)　·　[简体中文](README.zh-CN.md)

[![Search, hand off, verify and review](docs/assets/memory-hub-tour.gif)](https://jz35.github.io/Memory-Hub/demo.html)

**Try it** · Open the live demo to switch between **Codex**, **Cursor**, **Claude Code**, and **Antigravity**, inspect syntax-highlighted code and KaTeX formulas, follow a subagent thread, or load page 2 of a conversation instantaneously.

[View handoff](docs/assets/handoffs.png) · [View task board](docs/assets/board.png) · Synthetic data. No login required.

[![MIT](https://img.shields.io/badge/license-MIT-13795b)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-356b9a)](pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP-local%20server-6554c0)](docs/README.md)
[![CI](https://github.com/jz35/Memory-Hub/actions/workflows/ci.yml/badge.svg)](https://github.com/jz35/Memory-Hub/actions/workflows/ci.yml)
[![M8ven Score](https://m8ven.ai/badge/mcp/jz35-memory-hub-8q6j7y?v=f67543b4569c1e55126f7d6dbe38619c)](https://m8ven.ai/mcp/jz35-memory-hub-8q6j7y?s=readme)

[Local demo](#demo) · [Docs](docs/README.md) · [Contribute](CONTRIBUTING.md)

## What's new in v0.8.0 / v0.8.1

| Area | Highlights |
| --- | --- |
| ⚡ **13–21× faster hot paths** | Targeted incremental append (`191.6 → 9.13 ms` P50, `0` directory scans) and FTS5 search (`20.75 → ~1.6 ms`) on Scale-S; Scale-M (100K messages) append P95 `20.58 ms`. |
| 📖 **Editorial Markdown reader** | Redesigned v4 UI with semantic dark mode (`light-dark()`), sticky prompt outline, refined code blocks, KaTeX math, and role-filtered paging (`user,assistant`) that eliminates empty tool-only pages. |
| ✦ **First-class Antigravity** | Built-in `transcript.jsonl` + `transcript_full.jsonl` truncation recovery, read-only `conversation_summaries.db` workspace/subagent correlation, global MCP (incl. 0-byte configs), Recall Skill, hooks (`PreInvocation` debounce), and handoffs. |
| 🧩 **Unified adapters & structured default** | All agents routed through `AgentRegistry` (`use_adapter_registry=true`), structured handoffs promoted to default (`structured_handoff_enabled=true` with legacy G3 rollback), plus [50-case eval](docs/reports/eval-50-cases.md), [Scale-L 1M soak](docs/reports/scale-l-soak-report.md), and [architecture postmortem](docs/reports/architecture-and-postmortem.md). |

## One handoff, four agents

![Three robots share a project memory card](docs/assets/shared-memory.png)

Codex changed the verification code expiry to five minutes and left the exact 300-second boundary open. Cursor tested 299, 300, and 301 seconds. Claude Code flagged a concurrent-reuse race during review. Antigravity picked up the rollout checklist and delegated a subagent trace to verify client compatibility.

Open the original messages in Memory Hub to check what each agent verified and what still needs work.

| When you want to… | Use Memory Hub to… |
| --- | --- |
| 🔎 Recover a decision | Search across enabled sources and open the original message or available tool output. |
| 🤝 Switch agents | Leave a handoff with relevant files, open questions and next steps. Track who picked it up. |
| 💻 Switch devices | Pair devices through an optional sync server and select projects individually. |

Open a project to browse chats, handoffs and its task board. Use the project's `···` menu to connect tools. Change language and appearance in Settings.

## Connect your agents

Each project can use multiple agents. Choose which capabilities to enable for each one.

| Goal | Connection |
| --- | --- |
| Collect existing chats | Choose a built-in conversation source. Current integrations include Codex, Claude Code, Cursor and Antigravity. |
| Add another agent | Open the project's `··· → Tools → Add agent`. Configure a JSONL log folder and field mapping. Preview the messages and check visibility and project assignment before enabling collection. Convert other formats to JSONL first. |
| Let an agent search project history | Connect an MCP client to the local Memory Hub server. It can search authorized records even if it doesn't produce logs that Memory Hub can collect. |
| Keep context across sessions automatically | Preview and apply [lifecycle hooks](docs/guide/agent-hooks.md) for Codex, Claude Code, Cursor and Antigravity with dual-layer task checkpoints and offline spooling. |
| Delegate work | Configure an executor and project permissions separately. Task execution and review are experimental. |

## Download v0.8.0

Highlights in v0.8.0: **13–21× faster** targeted incremental append and FTS5 search, redesigned editorial Markdown reader with semantic dark mode, first-class **Antigravity** capture / MCP recall / lifecycle hooks / handoffs, device-level source onboarding with a 5-capability status matrix, role-filtered reader pagination, and redirected global config directory support. See the [v0.8.0 release report](docs/releases/release-0.8.0.md) for benchmarks and details.

[Windows x64](https://github.com/jz35/Memory-Hub/releases/download/v0.8.0/MemoryHub-Windows-x64.zip) · [macOS Apple Silicon](https://github.com/jz35/Memory-Hub/releases/download/v0.8.0/MemoryHub-macOS-arm64.zip) · [macOS Intel](https://github.com/jz35/Memory-Hub/releases/download/v0.8.0/MemoryHub-macOS-x86_64.zip) · [Linux amd64 (.deb)](https://github.com/jz35/Memory-Hub/releases/download/v0.8.0/MemoryHub-v0.8.0-Linux-amd64.deb)

Verify the matching [SHA-256 checksum](https://github.com/jz35/Memory-Hub/releases/tag/v0.8.0) before installing. All desktop packages bundle `memory-hub-hook` for automatic hooks. The Linux package was tested on Ubuntu 24.04.

## Start with your own project

1. **Install the desktop app** for your platform. See [Windows](docs/guide/windows-desktop.md) or [macOS](docs/guide/macos-desktop.md). For browser mode, use the source setup below.
2. **Add a folder.** Enable the conversation sources you want. Check that a known message appears under the correct project.
3. **Connect an agent.** Preview the MCP configuration in project settings before applying it. Optionally enable [automatic memory hooks](docs/guide/agent-hooks.md) from `··· → Tools` so new chats recover active task context automatically. Reload the client, then ask in a new chat:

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

Search for **verification code**. The Codex source changes the expiry from ten to five minutes. The Cursor reply says the tests have **not run**. To revisit the demo, reuse the directory with `serve` and `open`.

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
