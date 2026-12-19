"""API, MCP and end-to-end subprocess hook tests against a live local server."""

from contextlib import contextmanager
import json
import socket
import subprocess
import sys
import threading
import time
from urllib.request import ProxyHandler, Request, build_opener

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import pytest
import uvicorn

from memory_hub.api.app import create_app
from memory_hub.config import HubConfig


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def live_hub(tmp_path, *, allow_writes=True):
    config = HubConfig.initialize(tmp_path / "hub")
    config.port = _free_port()
    config.allow_agent_handoff_writes = allow_writes
    config.save()
    app = create_app(config)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=config.port, log_level="error", access_log=False)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{config.port}"
    opener = build_opener(ProxyHandler({}))
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            with opener.open(f"{url}/health", timeout=0.5) as resp:
                if resp.status == 200:
                    break
        except Exception:
            time.sleep(0.05)
    else:
        raise RuntimeError("test server did not start")
    try:
        yield config, url, opener
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _admin(url, token, path, payload=None):
    req = Request(
        f"{url}{path}",
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST" if payload is not None else "GET",
    )
    with build_opener(ProxyHandler({})).open(req, timeout=5) as resp:
        return json.load(resp)


def _run_hook_cli(data_dir, tool, stdin_obj):
    proc = subprocess.run(
        [sys.executable, "-P", "-m", "memory_hub.integrations.hooks", "--data-dir", str(data_dir), "--tool", tool],
        input=json.dumps(stdin_obj),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=10,
    )
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


def test_hook_endpoint_auth_and_settings_persistence(tmp_path):
    with live_hub(tmp_path) as (config, url, _):
        with httpx.Client(trust_env=False) as client:
            # Missing token -> 401
            assert client.post(f"{url}/admin/hooks/event", json={"event": "session_start"}).status_code == 401
            # Read token -> 403
            assert (
                client.post(
                    f"{url}/admin/hooks/event",
                    headers={"Authorization": f"Bearer {config.read_token}"},
                    json={"event": "session_start"},
                ).status_code
                == 403
            )
            # Browser Origin rejected -> 403
            assert (
                client.post(
                    f"{url}/admin/hooks/event",
                    headers={"Authorization": f"Bearer {config.admin_token}", "Origin": "http://evil.example"},
                    json={"event": "session_start"},
                ).status_code
                == 403
            )
            # Admin token succeeds
            status = client.get(
                f"{url}/admin/hooks/status",
                headers={"Authorization": f"Bearer {config.admin_token}"},
            )
            assert status.status_code == 200
            assert status.json()["hook_mode"] == "auto"

        updated = _admin(
            url,
            config.admin_token,
            "/admin/action",
            {"action": "hook_settings", "hook_mode": "strict", "hook_overview_tokens": 350, "hook_prompt_tokens": 900},
        )
        assert updated["hook_mode"] == "strict"
        reloaded = HubConfig.load(config.data_dir)
        assert reloaded.hook_mode == "strict"
        assert reloaded.hook_overview_tokens == 350
        assert reloaded.hook_prompt_tokens == 900


@pytest.mark.asyncio
async def test_cross_agent_hook_handoff_and_mcp_checkpoints(tmp_path):
    project = tmp_path / "repo"
    project.mkdir()
    with live_hub(tmp_path) as (config, url, _):
        pid = _admin(
            url,
            config.admin_token,
            "/admin/action",
            {"action": "project_add", "name": "DemoRepo", "paths": [str(project)]},
        )["id"]

        # Codex saves semantic checkpoint via MCP.
        async with (
            httpx.AsyncClient(headers={"Authorization": f"Bearer {config.read_token}"}, trust_env=False) as http,
            streamable_http_client(f"{url}/mcp", http_client=http) as (reader, writer, _),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            saved = await session.call_tool(
                "save_checkpoint",
                {
                    "project_id": pid,
                    "title": "Auth expiry fix",
                    "summary": "Reduced verification code lifetime to 5 minutes.",
                    "decisions": ["Reject code at t=300s"],
                    "remaining": ["Add concurrency guard"],
                    "files": ["auth.py"],
                    "tool": "codex",
                },
            )
            assert not saved.isError
            saved_payload = json.loads(saved.content[0].text)
            task_id = saved_payload["task_id"]

            listed = await session.call_tool("list_memory_tasks", {"project_id": pid})
            assert not listed.isError
            assert json.loads(listed.content[0].text)["items"][0]["id"] == task_id

            ctx = await session.call_tool("get_task_context", {"project_id": pid, "task_id": task_id, "max_tokens": 500})
            assert not ctx.isError
            assert "t=300s" in json.loads(ctx.content[0].text)["rendered_context"]

        # Codex Stop hook records final reply as an automatic checkpoint.
        _run_hook_cli(
            config.data_dir,
            "codex",
            {
                "hook_event_name": "Stop",
                "cwd": str(project),
                "session_id": "codex-s1",
                "turn_id": "turn-1",
                "prompt": "Continue auth expiry fix",
                "last_assistant_message": "Boundary tests passed at 299s/300s/301s. Next: concurrency lock.",
            },
        )

        # Claude Code opens a fresh session and gets context automatically with no manual handoff.
        claude_start = _run_hook_cli(
            config.data_dir,
            "claude",
            {"hook_event_name": "SessionStart", "cwd": str(project), "session_id": "claude-s2"},
        )
        assert "Auth expiry fix" in claude_start["hookSpecificOutput"]["additionalContext"]

        claude_prompt = _run_hook_cli(
            config.data_dir,
            "claude",
            {
                "hook_event_name": "UserPromptSubmit",
                "cwd": str(project),
                "session_id": "claude-s2",
                "prompt": "Continue auth expiry fix concurrency lock",
            },
        )
        injected = claude_prompt["hookSpecificOutput"]["additionalContext"]
        assert "Reject code at t=300s" in injected
        assert "Boundary tests passed at 299s/300s/301s" in injected

        # Consecutive turn on same task with unchanged state is deduplicated.
        claude_dup = _run_hook_cli(
            config.data_dir,
            "claude",
            {
                "hook_event_name": "UserPromptSubmit",
                "cwd": str(project),
                "session_id": "claude-s2",
                "prompt": "next step",
            },
        )
        assert claude_dup == {}


@pytest.mark.asyncio
async def test_mcp_save_checkpoint_respects_write_disabled(tmp_path):
    project = tmp_path / "repo"
    project.mkdir()
    with live_hub(tmp_path, allow_writes=False) as (config, url, _):
        pid = _admin(
            url,
            config.admin_token,
            "/admin/action",
            {"action": "project_add", "name": "ReadOnlyRepo", "paths": [str(project)]},
        )["id"]
        async with (
            httpx.AsyncClient(headers={"Authorization": f"Bearer {config.read_token}"}, trust_env=False) as http,
            streamable_http_client(f"{url}/mcp", http_client=http) as (reader, writer, _),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            res = await session.call_tool("save_checkpoint", {"project_id": pid, "summary": "Should fail"})
            assert res.isError
            assert "disabled" in res.content[0].text.lower()
