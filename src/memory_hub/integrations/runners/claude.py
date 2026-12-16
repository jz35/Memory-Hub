"""Claude Code CLI adapter. Only a locally pinned profile can be selected."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from threading import Event
import time
from uuid import UUID

from ..worker_runner import RunnerCapabilities
from ..agent_runner import RunCancelled
from ..collaboration_policy import require, build_execution_env, digest
from ..process_control import run_process
from .claude_events import ClaudeStream, classify


def local_profile():
    settings = Path.home() / ".claude/settings.json"
    raw = json.loads(settings.read_text(encoding="utf-8-sig"))["env"]
    return {
        k: raw[k]
        for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")
        if k in raw
    }


class ClaudeCodeRunner:
    def __init__(self, cli=None, profile=local_profile):
        self.cli = Path(cli or Path.home() / ".local/bin" / ("claude.exe" if os.name == "nt" else "claude"))
        self.profile = profile
        self._verified_cli = None

    def capabilities(self):
        return RunnerCapabilities("claude", True)

    def environment(self, policy):
        profile = self.profile()
        require(policy.provider_profile_ref == digest(profile), "profile changed")
        env = build_execution_env(
            policy.provider_profile_ref, os.environ, {policy.provider_profile_ref: profile}, policy.model
        )
        require(
            env["ANTHROPIC_BASE_URL"].rstrip("/") in (
                "https://api.deepseek.com/anthropic", "https://api.anthropic.com"
            ), "profile endpoint"
        )
        env.update(
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", DISABLE_AUTOUPDATER="1", CLAUDE_CODE_MAX_RETRIES="0"
        )
        return env

    def probe(self, policy):
        env = self.environment(policy)
        require(self.cli.is_absolute() and self.cli.is_file(), "CLI unavailable")
        stat = self.cli.stat()
        signature = (self.cli, stat.st_ino, stat.st_mtime_ns, stat.st_size)
        if self._verified_cli == signature:
            return self.capabilities()
        with tempfile.TemporaryDirectory() as cwd:
            result = subprocess.run(
                [str(self.cli), "--version"],
                cwd=cwd,
                env={k: v for k, v in env.items() if not k.startswith("ANTHROPIC_")},
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        match = re.match(rb"(\d+)\.(\d+)\.(\d+)\b", result.stdout)
        require(
            result.returncode == 0 and match and tuple(map(int, match.groups())) >= (2, 1, 335),
            "unsupported CLI version",
        )
        self._verified_cli = signature
        return self.capabilities()

    def interrupt(self, run):
        run.cancel.set()

    def reconcile_session(self, session, path):
        require(str(UUID(session)) == session, "invalid CLI session")
        projects = Path.home() / ".claude/projects"
        for file in projects.glob(f"*/{session}.jsonl"):
            if file.resolve() != file or not file.is_file():
                continue
            with file.open("rb") as f:
                for line in f:
                    row = json.loads(line)
                    if row.get("sessionId") == session and row.get("cwd"):
                        return Path(row["cwd"]).resolve() == path
        return False

    def resume(self, run, session):
        require(self.reconcile_session(session, run.path), "session unavailable")
        return self._execute(run, session)

    def start(self, run):
        return self._execute(run, None)

    def _execute(self, run, session):
        env = self.environment(run.policy)
        tools = sorted("mcp__hub__" + name for name in run.tools.schema)
        stream = ClaudeStream(
            run.attempt_id,
            run.policy.model,
            [env.get(k) for k in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")],
            tools,
            session,
        )

        bound = Event()

        def receive(line):
            previous = stream.session
            events = stream.feed(line)
            if stream.session and not previous:
                run.bind(stream.session, run.policy.model)
                bound.set()
            for event in events:
                if run.emit(event) is False and event.kind == "tool_call":
                    # A replayed transcript entry requires no new tool side effect.
                    stream.operations[stream.operation_by_call[event.tool_call_id]] -= 1
            if stream.stop_reason in (
                "permission",
                "session_mismatch",
                "model_mismatch",
                "cli_error",
                "authentication",
                "balance",
                "event_conflict",
                "invalid_sequence",
            ):
                raise ValueError("invalid runner stream")

        def session_ready():
            # The CLI's tool relay and stdout can deliver the first request in either order.
            deadline = time.monotonic() + min(45, max(0, run.remaining()))
            while not run.cancel.is_set() and not stream.stop_reason and stream.final is None:
                if bound.is_set():
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                bound.wait(min(0.05, remaining))
            return False

        with run.tools.broker(session_ready) as config:
            args = [
                str(self.cli),
                "-p",
                "--bare",
                "--restricted",
                "--disable-slash-commands",
                "--strict-mcp-config",
                "--setting-sources",
                "",
                "--permission-mode",
                "dontAsk",
                "--tools",
                "",
                "--mcp-config",
                str(config),
                "--allowedTools",
                ",".join(tools),
                "--model",
                run.policy.model,
                "--output-format",
                "stream-json",
                "--verbose",
            ]
            if session:
                args.extend(["--resume", session])
            require(run.check())
            try:
                code, stderr = run_process(
                    args,
                    run.path,
                    env,
                    run.handoff.encode(),
                    receive,
                    run.cancel,
                    run.remaining(),
                    run.process,
                    classify,
                )
            except RunCancelled:
                if not run.tools.denied:
                    raise
                stream.stop_reason = "permission"
                code, stderr = None, ""
            except ValueError:
                if not stream.stop_reason:
                    raise
                code, stderr = None, ""
        if stream.operations != run.tools.receipts:
            stream.failed = True
        return stream.result(code, stderr)
