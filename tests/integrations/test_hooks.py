"""Tests for stdlib hook bridge normalization, offline spooling and client config previews."""

import json
import os
import subprocess

import pytest

from memory_hub.config import HubConfig
from memory_hub.integrations.clients import IntegrationManager, _format_hook_arg, _resolve_hook_invocation
from memory_hub.integrations.hooks import (
    HookSpool,
    format_hook_output,
    normalize_hook_payload,
    run_hook_event,
)
from memory_hub.storage.store import HubStore


def test_normalize_and_format_three_clients():
    # Codex
    codex_start = normalize_hook_payload(
        {"hook_event_name": "SessionStart", "cwd": "/proj", "session_id": "cs1"},
        tool="codex",
    )
    assert codex_start["tool"] == "codex"
    assert codex_start["event"] == "session_start"
    assert format_hook_output("codex", "SessionStart", "session_start", {"additional_context": "ctx"}) == {
        "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "ctx"}
    }
    assert format_hook_output("codex", "Stop", "stop", {"decision": "block", "reason": "save"}) == {
        "decision": "block",
        "reason": "save",
    }

    # Claude Code
    claude_prompt = normalize_hook_payload(
        {"hook_event_name": "UserPromptSubmit", "cwd": "/proj", "session_id": "cl1", "prompt": "hi"},
        tool="claude",
    )
    assert claude_prompt["tool"] == "claude"
    assert claude_prompt["event"] == "prompt_submit"
    assert format_hook_output("claude", "UserPromptSubmit", "prompt_submit", {"additional_context": "ctx"}) == {
        "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "ctx"}
    }

    # Cursor
    cursor_prompt = normalize_hook_payload(
        {
            "hook_event_name": "beforeSubmitPrompt",
            "workspace_roots": ["/proj"],
            "conversation_id": "cur1",
            "generation_id": "gen1",
            "prompt": "resume",
        },
        tool="auto",
    )
    assert cursor_prompt["tool"] == "cursor"
    assert cursor_prompt["event"] == "prompt_submit"
    assert cursor_prompt["cwd"] == "/proj"
    assert cursor_prompt["turn_id"] == "gen1"
    assert format_hook_output("cursor", "beforeSubmitPrompt", "prompt_submit", {"additional_context": "ctx"}) == {
        "continue": True,
        "additional_context": "ctx",
    }
    assert format_hook_output("cursor", "beforeSubmitPrompt", "prompt_submit", {"additional_context": ""}) == {
        "continue": True,
    }
    assert format_hook_output("cursor", "sessionStart", "session_start", {"additional_context": "hello"}) == {
        "additional_context": "hello",
    }

    cursor_stop = normalize_hook_payload(
        {
            "hook_event_name": "afterAgentResponse",
            "workspace_roots": ["/proj"],
            "conversation_id": "cur1",
            "generation_id": "gen1",
            "text": "Finished step.",
        },
        tool="cursor",
    )
    assert cursor_stop["event"] == "stop"
    assert cursor_stop["assistant_message"] == "Finished step."
    assert cursor_stop["idempotency_key"] == "stop:cur1:gen1"


def test_offline_spool_and_cached_overview(tmp_path):
    hub_dir = tmp_path / "hub"
    hub_dir.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    other = tmp_path / "other"
    other.mkdir()

    spool = HookSpool(hub_dir)
    spool.save_overview(
        str(proj),
        {"project_id": "p1", "name": "Demo", "overview_text": "Cached summary for p1", "digest": "abc"},
    )
    # Previously seen project serves cached overview when offline.
    out = run_hook_event(
        {"hook_event_name": "SessionStart", "cwd": str(proj), "session_id": "s1"},
        hub_dir,
        tool="codex",
        capture_git=False,
    )
    assert "Cached summary for p1" in out["hookSpecificOutput"]["additionalContext"]
    assert "offline cached snapshot" in out["hookSpecificOutput"]["additionalContext"]

    # Ambiguous multi-root workspace does not return a cached project.
    spool.save_overview(
        str(other),
        {"project_id": "p2", "name": "Other", "overview_text": "Other summary", "digest": "def"},
    )
    assert spool.load_overview("", [str(proj), str(other)]) is None

    # Stop event queues locally and exits cleanly with empty dict.
    stop_out = run_hook_event(
        {
            "hook_event_name": "Stop",
            "cwd": str(proj),
            "session_id": "s1",
            "turn_id": "t1",
            "last_assistant_message": "Offline reply",
        },
        hub_dir,
        tool="codex",
        capture_git=False,
    )
    assert stop_out == {}
    assert spool.queue_size() == 1

    # Draining submits the queued batch once and clears the spool file.
    sent = []

    def fake_post(path, body):
        sent.append((path, body))
        return {"processed": len(body["events"]), "deduplicated": 0, "skipped": 0}

    stats = spool.drain(fake_post)
    assert stats == {"processed": 1, "deduplicated": 0, "skipped": 0, "remaining": 0}
    assert spool.queue_size() == 0
    assert sent[0][0] == "/admin/hooks/flush"
    assert sent[0][1]["events"][0]["idempotency_key"] == "stop:s1:t1"


@pytest.mark.parametrize(
    ("tool", "rel_path", "initial"),
    [
        (
            "codex",
            ".codex/hooks.json",
            json.dumps({"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "keep-me"}]}]}}),
        ),
        (
            "claude",
            ".claude/settings.json",
            json.dumps(
                {
                    "model": "keep-model",
                    "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo keep"}]}]},
                }
            ),
        ),
        (
            "cursor",
            ".cursor/hooks.json",
            json.dumps({"version": 1, "hooks": {"afterFileEdit": [{"command": "echo keep"}]}}),
        ),
    ],
)
def test_preview_apply_idempotent_and_restore_hooks(tmp_path, tool, rel_path, initial):
    config = HubConfig.initialize(tmp_path / "hub")
    store = HubStore(config.db_path)
    project = tmp_path / "project"
    project.mkdir()
    pid = store.create_project("HooksDemo", [str(project)])
    manager = IntegrationManager(config, store)
    target = project / rel_path
    target.parent.mkdir(parents=True)
    target.write_text(initial, encoding="utf-8")

    try:
        preview = manager.preview_hooks(pid, tool)
        assert target.read_text(encoding="utf-8") == initial
        assert preview["files"][0]["path"] == rel_path
        assert preview["files"][0]["changed"] is True

        applied = manager.apply(preview["id"])
        assert applied["changed"] is True
        merged = json.loads(target.read_text(encoding="utf-8"))
        assert "keep" in json.dumps(merged)
        assert "memory_hub.integrations.hooks" in json.dumps(merged)

        # Second preview is idempotent (no duplicate hook entries).
        second = manager.preview_hooks(pid, tool)
        assert second["files"][0]["changed"] is False
        assert manager.apply(second["id"])["changed"] is False

        # Conflict check protects user edits before restore.
        manager.restore(applied["journal_id"])
        assert target.read_text(encoding="utf-8") == initial
    finally:
        store.close()


def test_hook_command_quoting_windows_powershell_and_posix(tmp_path):
    assert _format_hook_arg(r"D:\venv\Scripts\python.exe", tool="codex", is_exe=True, windows=True) == (
        r"D:\venv\Scripts\python.exe"
    )
    assert _format_hook_arg(r"C:\Users\A $B\python.exe", tool="codex", is_exe=True, windows=True) == (
        "& 'C:\\Users\\A $B\\python.exe'"
    )
    assert _format_hook_arg(r"C:\Users\A $B\hub", tool="codex", is_exe=False, windows=True) == (
        "'C:\\Users\\A $B\\hub'"
    )
    assert _format_hook_arg(r"D:\venv\python.exe", tool="claude", is_exe=True, windows=True) == (
        '"D:\\venv\\python.exe"'
    )
    assert _format_hook_arg("/opt/my app/python", tool="codex", is_exe=True, windows=False) == (
        "'/opt/my app/python'"
    )

    if os.name == "nt":
        config = HubConfig.initialize(tmp_path / "hub")
        store = HubStore(config.db_path)
        try:
            manager = IntegrationManager(config, store)
            cmd = manager._hook_command("codex")
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", cmd],
                input="{}",
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert proc.returncode == 0, proc.stderr
        finally:
            store.close()


def test_resolve_hook_invocation_and_entry_detection(tmp_path):
    # Frozen Windows install with spaces -> PowerShell '&' invocation to sibling helper exe.
    assert _resolve_hook_invocation(
        "codex",
        frozen=True,
        executable=r"C:\Program Files\Memory Hub\MemoryHub.exe",
        windows=True,
    ) == [r"& 'C:\Program Files\Memory Hub\memory-hub-hook.exe'"]


def test_antigravity_hook_normalization_debounce_output_and_preview(tmp_path):
    # PreInvocation invocationNum == 0 proceeds; invocationNum > 0 is debounced cleanly.
    first = normalize_hook_payload(
        {
            "hookEventName": "PreInvocation",
            "conversationId": "ag-conv-1",
            "workspacePaths": ["/proj"],
            "lastUserInput": "resume auth",
            "invocationNum": 0,
            "transcriptPath": "/home/u/.gemini/antigravity/brain/ag-conv-1/.system_generated/logs/transcript.jsonl",
        },
        tool="auto",
    )
    assert first is not None
    assert first["tool"] == "antigravity"
    assert first["event"] == "prompt_submit"
    assert first["native_session_id"] == "ag-conv-1"
    assert first["prompt"] == "resume auth"

    debounced = normalize_hook_payload(
        {
            "hookEventName": "PreInvocation",
            "conversationId": "ag-conv-1",
            "workspacePaths": ["/proj"],
            "invocationNum": 2,
        },
        tool="auto",
    )
    assert debounced is None

    # Strict protojson output contracts.
    assert format_hook_output("antigravity", "PreInvocation", "prompt_submit", {"additional_context": "hello"}) == {
        "injectSteps": [{"systemMessage": {"systemMessage": "hello"}}]
    }
    assert format_hook_output("antigravity", "SessionStart", "session_start", {"additional_context": ""}) == {}
    assert format_hook_output("antigravity", "Stop", "stop", {"decision": "block", "reason": "Save checkpoint"}) == {
        "decision": "continue",
        "reason": "Save checkpoint",
    }

    # Global & project hook preview/apply/idempotency/restore preserve existing named hooks.
    config = HubConfig.initialize(tmp_path / "hub")
    store = HubStore(config.db_path)
    project = tmp_path / "project"
    project.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    pid = store.create_project("AGHooks", [str(project)])
    manager = IntegrationManager(config, store)
    manager.home = home
    existing_hooks = {"other-hook": {"PreToolUse": [{"matcher": "run_command", "hooks": [{"command": "echo ok"}]}]}}
    global_path = home / ".gemini/config/hooks.json"
    global_path.parent.mkdir(parents=True)
    global_path.write_text(json.dumps(existing_hooks), encoding="utf-8")

    try:
        gp = manager.preview_global_hooks("antigravity")
        assert gp["files"][0]["path"] == ".gemini/config/hooks.json"
        ga = manager.apply(gp["id"])
        data = json.loads(global_path.read_text(encoding="utf-8"))
        assert "other-hook" in data
        assert set(data["memory-hub"]) == {"SessionStart", "PreInvocation", "Stop"}
        assert manager.preview_global_hooks("antigravity")["files"][0]["changed"] is False
        manager.restore(ga["journal_id"])
        assert json.loads(global_path.read_text(encoding="utf-8")) == existing_hooks

        pp = manager.preview_hooks(pid, "antigravity")
        assert pp["files"][0]["path"] == ".agents/hooks.json"
        pa = manager.apply(pp["id"])
        assert (project / ".agents/hooks.json").is_file()
        assert manager.preview_hooks(pid, "antigravity")["files"][0]["changed"] is False
        manager.restore(pa["journal_id"])
        assert not (project / ".agents/hooks.json").exists()
    finally:
        store.close()

    # Frozen macOS app bundle -> POSIX-quoted sibling helper binary.
    assert _resolve_hook_invocation(
        "claude",
        frozen=True,
        executable="/Applications/Memory Hub.app/Contents/MacOS/MemoryHub",
        windows=False,
    ) == ["'/Applications/Memory Hub.app/Contents/MacOS/memory-hub-hook'"]

    # Linux .deb install -> /usr/bin/memory-hub-hook when present.
    deb_bin = tmp_path / "memory-hub-hook"
    deb_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    assert _resolve_hook_invocation(
        "codex",
        frozen=False,
        executable="/usr/bin/python3",
        module_file="/opt/memory-hub/memory_hub/integrations/clients.py",
        linux_bin=deb_bin,
        windows=False,
    ) == [str(deb_bin)]

    # Source checkout -> python -P -m memory_hub.integrations.hooks.
    assert _resolve_hook_invocation(
        "codex",
        frozen=False,
        executable=r"D:\venv\Scripts\python.exe",
        windows=True,
    ) == [r"D:\venv\Scripts\python.exe", "-P", "-m", "memory_hub.integrations.hooks"]

    # Existing-entry detection recognizes both packaged helper and module invocations.
    assert IntegrationManager._is_hub_hook_entry(
        {"command": "'/Applications/Memory Hub.app/Contents/MacOS/memory-hub-hook' --tool cursor"}
    )
    assert IntegrationManager._is_hub_hook_entry(
        {"hooks": [{"type": "command", "command": "/usr/bin/memory-hub-hook --data-dir /tmp/h --tool codex"}]}
    )
    assert IntegrationManager._is_hub_hook_entry(
        {"hooks": [{"type": "command", "command": "python -P -m memory_hub.integrations.hooks --tool claude"}]}
    )
    assert not IntegrationManager._is_hub_hook_entry(
        {"hooks": [{"type": "command", "command": "echo keep-me"}]}
    )
