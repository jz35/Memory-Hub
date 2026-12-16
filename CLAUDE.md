# Claude Code · Memory Hub

@AGENTS.md

Read [the shared repository instructions](AGENTS.md) if imports are unavailable. They apply to every Claude Code session.

- Start with `git status --short` and the tests closest to the change. Use [the architecture map](docs/README.md) to locate the responsible layer.
- For Claude Code integration, distinguish transcript discovery in `ingestion/` from CLI execution in `integrations/runners/claude.py` and event decoding in `claude_events.py`. A successful import does not prove CLI availability.
- For runner changes start with `python -m pytest -q tests/integrations/test_claude_events.py tests/integrations/test_claude_runner.py`. Exercise cancellation, failed authentication and incomplete output when relevant.
- Use synthetic transcripts. Do not read the developer's Claude profile, reuse live sessions or start nested paid agent calls during ordinary tests. Keep local permissions and MCP credentials outside Git.
- Summarize changed behavior, test evidence and any unverified platform. See [CONTRIBUTING.md](CONTRIBUTING.md) for the full checks.
