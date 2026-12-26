"""Real loopback HTTP and official SDK; no mocked MCP transport."""

import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from memory_hub.config import HubConfig
from memory_hub.storage.store import HubStore


@pytest.mark.asyncio
@pytest.mark.parametrize("delegation", [False, True])
async def test_official_client_reads_history_and_respects_handoff_settings_over_http(tmp_path, delegation):
    config = HubConfig.initialize(tmp_path / "hub")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        config.port = sock.getsockname()[1]
    config.save()
    store = HubStore(config.db_path)
    pid = store.create_project("transport-fixture", [str(tmp_path)])
    for tool, text in [("codex", "验证码先10分钟"), ("cursor", "验证码改为5分钟；尚未验证")]:
        store.add_message(pid, "s", tool, "m", "user", text, source="fixture", position=0)
    long_text = "历史背景。" * 3000 + "UNIQUEHTTPQZ9284最新要求。"
    store.add_message(pid, "s", "codex", "long", "user", long_text, source="fixture", position=1)
    from memory_hub.sync.identity import SyncIdentity
    from memory_hub.sync.store import SyncStore
    remote = HubStore(tmp_path / 'remote' / 'hub.db')
    remote_pid = remote.create_project('remote', ['/synthetic/windows/project'])
    SyncIdentity(remote).bind_project(remote_pid, 'transport-global')
    SyncIdentity(store).bind_project(pid, 'transport-global')
    remote_device = SyncIdentity(remote).device_id
    remote.add_message(remote_pid, 'remote-chat', 'cursor', 'tool', 'tool', 'REMOTEEVIDENCE tool output',
                       source='synthetic-remote', position=0, timestamp='2020-01-01T00:00:00Z',
                       evidence={'call_id': 'remote-call', 'tool_name': 'shell', 'exit_code': 0})
    SyncStore(store).apply_batch(SyncStore(remote).pending(100), '1')
    remote.close()
    store.close()
    env = {**os.environ, "PYTHONPATH": str(Path("src").resolve())}
    env["MEMORY_HUB_AGENT_PROJECTS"] = pid if delegation else ""
    process = subprocess.Popen(
        [sys.executable, "-m", "memory_hub", "--data-dir", str(config.data_dir), "serve"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    url = f"http://127.0.0.1:{config.port}"
    try:
        async with httpx.AsyncClient(trust_env=False) as http:
            for _ in range(100):
                if process.poll() is not None:
                    raise AssertionError(process.stderr.read().decode(errors="replace"))
                try:
                    response = await http.get(url + "/health", timeout=0.2)
                    if response.status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                await asyncio.sleep(0.1)
            else:
                raise AssertionError("local server did not start")
            assert (await http.post(url + "/mcp", json={})).status_code == 401

        async with (
            httpx.AsyncClient(
                headers={"Authorization": "Bearer " + config.read_token}, trust_env=False
            ) as http,
            streamable_http_client(url + "/mcp", http_client=http) as (reader, writer, _),
        ):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                listed = await session.list_tools()
                schemas = {tool.name: tool.inputSchema["properties"] for tool in listed.tools}
                for name in ("search_context", "read_conversation"):
                    fields = schemas[name]
                    assert fields["limit"]["minimum"] == 1
                    assert fields["limit"]["maximum"] == 100
                    assert fields["max_chars"]["minimum"] == 256
                    assert fields["max_chars"]["maximum"] == 12000
                    assert fields["cursor"]["description"]
                assert schemas["search_context"]["query"]["maxLength"] == 2000
                for invalid in ({"query": "x" * 2001}, {"limit": 101}, {"max_chars": 255}):
                    result = await session.call_tool(
                        "search_context", {"project_id": pid, "query": "test", **invalid}
                    )
                    assert result.isError
                expected = {
                    "resolve_project",
                    "list_projects",
                    "list_topics",
                    "search_context",
                    "read_conversation",
                    "get_topic_context",
                    "create_handoff",
                    "list_handoffs",
                    "get_handoff",
                    "get_structured_handoff",
                    "batch_read_handoff_evidence",
                    "update_handoff_status",
                    "list_memory_tasks",
                    "get_task_context",
                    "save_checkpoint",
                }
                writes = {"create_handoff", "update_handoff_status", "save_checkpoint"}
                writes |= {"delegate_subtask", "start_task", "revise_task", "submit_review", "cancel_task", "confirm_task_complete"}
                expected |= writes | {"list_available_agents", "list_subtasks", "list_tasks", "get_task", "get_task_result", "wait_task", "read_task_events", "read_task_evidence"}
                if delegation:
                    writes |= {"start_agent_run", "cancel_agent_run", "retry_agent_run", "delegate_handoff"}
                    expected |= writes | {"get_agent_run", "wait_agent_run"}
                assert {t.name for t in listed.tools} == expected
                assert {t.name for t in listed.tools if not t.annotations.readOnlyHint} == writes
                assert all(t.annotations.destructiveHint is False for t in listed.tools)
                found = await session.call_tool("search_context", {"project_id": pid, "query": "验证码"})
                assert not found.isError
                payload = json.loads(found.content[0].text)
                assert {m["session_id"].split(":")[0] for m in payload["items"]} == {"cursor", "codex"}
                tail = await session.call_tool(
                    "search_context", {"project_id": pid, "query": "UNIQUEHTTPQZ9284", "max_chars": 256}
                )
                assert not tail.isError
                excerpt = json.loads(tail.content[0].text)["items"][0]
                assert "UNIQUEHTTPQZ9284" in excerpt["text"] and excerpt["text_offset"] > 0
                assert (
                    long_text[excerpt["text_offset"] : excerpt["text_offset"] + len(excerpt["text"])]
                    == excerpt["text"]
                )
                read = await session.call_tool(
                    "read_conversation", {"project_id": pid, "session_id": "cursor:s"}
                )
                assert "5分钟" in read.content[0].text
                remote_hit = await session.call_tool('search_context', {'project_id': pid, 'query': 'REMOTEEVIDENCE'})
                item = json.loads(remote_hit.content[0].text)['items'][0]
                assert item['device_id'] == remote_device and item['is_remote']
                original = await session.call_tool('read_conversation', {'project_id': pid, 'session_id': item['session_id']})
                assert json.loads(original.content[0].text)['items'][0]['evidence']['call_id'] == 'remote-call'
                path = await session.call_tool('resolve_project', {'path': '/synthetic/windows/project'})
                assert json.loads(path.content[0].text)['project_id'] is None
                denied = await session.call_tool(
                    "read_conversation", {"project_id": "other", "session_id": "cursor:s"}
                )
                assert denied.isError
                handoff_args = {
                    "project_id": pid, "title": "Transport handoff", "summary": "Update required",
                    "next_steps": ["Review"], "files": ["src/app.py"], "to_tool": "cursor",
                    "source_session_id": "codex:s",
                }
                created = await session.call_tool("create_handoff", handoff_args)
                assert not created.isError
                hid = json.loads(created.content[0].text)["id"]
                detail = await session.call_tool("get_handoff", {"handoff_id": hid, "project_id": pid})
                assert json.loads(detail.content[0].text)["status"] == "open"
                pickup = {"handoff_id": hid, "status": "accepted", "project_id": pid, "expected_status": "open"}
                wrong_project = await session.call_tool("update_handoff_status", {**pickup, "project_id": "other"})
                assert wrong_project.isError
                accepted = await session.call_tool("update_handoff_status", pickup)
                assert not accepted.isError
                completed = await session.call_tool("update_handoff_status", {
                    **pickup, "status": "done", "expected_status": "accepted",
                })
                assert json.loads(completed.content[0].text)["status"] == "done"
                stale = await session.call_tool("update_handoff_status", pickup)
                assert json.loads(stale.content[0].text)["conflict"] is True
                settings = await http.post(url + "/admin/action",
                                           headers={"Authorization": "Bearer " + config.admin_token},
                                           json={"action": "handoff_settings", "allow_agent_handoff_writes": False})
                assert settings.status_code == 200, settings.text
                for tool, args in [
                    ("create_handoff", handoff_args),
                    ("update_handoff_status", {"handoff_id": hid, "status": "done"}),
                ]:
                    blocked = await session.call_tool(tool, args)
                    assert blocked.isError and "disabled" in blocked.content[0].text
                detail = await session.call_tool("get_handoff", {"handoff_id": hid})
                assert not detail.isError
                assert json.loads(detail.content[0].text)["status"] == "done"
                handoffs = await session.call_tool("list_handoffs", {"project_id": pid, "status": None})
                assert [row["id"] for row in json.loads(handoffs.content[0].text)["items"]] == [hid]
                assert not HubConfig.load(config.data_dir).allow_agent_handoff_writes
                if delegation:
                    request = {"handoff_id": hid, "project_path": str(tmp_path), "request_id": "transport"}
                    started = await session.call_tool("start_agent_run", request)
                    assert not started.isError, started
                    record = json.loads(started.content[0].text)
                    assert record["status"] == "queued"
                    repeated = await session.call_tool("start_agent_run", request)
                    assert json.loads(repeated.content[0].text)["id"] == record["id"]
                    lookup = {"project_id": pid, "run_id": record["id"]}
                    finished = await session.call_tool("wait_agent_run", {**lookup, "wait_seconds": 10})
                    result = json.loads(finished.content[0].text)
                    assert result["status"] == "failed" and result["error"]
                    fetched = await session.call_tool("get_agent_run", lookup)
                    assert json.loads(fetched.content[0].text) == result
                    foreign = await session.call_tool("get_agent_run", {**lookup, "project_id": "foreign"})
                    assert foreign.isError
                    retried = await session.call_tool("retry_agent_run", {**lookup, "request_id": "second"})
                    assert json.loads(retried.content[0].text)["retry_of"] == record["id"]
                    params = {"project_id": pid, "handoff_id": hid}
                    assert (await http.get(url + "/api/ui/agent-runs", params=params)).status_code == 401
                    ticket = await http.post(
                        url + "/admin/action", json={"action": "ui_ticket"},
                        headers={"Authorization": "Bearer " + config.admin_token},
                    )
                    login = await http.post(
                        url + "/api/ui/session", json={"ticket": ticket.json()["ticket"]},
                        headers={"Origin": url},
                    )
                    assert login.status_code == 200
                    attempts = await http.get(url + "/api/ui/agent-runs", params=params)
                    assert attempts.status_code == 200 and attempts.json()["can_retry"]
                    assert result in attempts.json()["items"]
                    retry = {**lookup, "operation": "retry", "request_id": "browser"}
                    denied = await http.post(url + "/api/ui/agent-runs", json=retry, headers={"Origin": url})
                    assert denied.status_code == 403
                    accepted = await http.post(
                        url + "/api/ui/agent-runs", json=retry,
                        headers={"Origin": url, "X-CSRF-Token": login.json()["csrf"]},
                    )
                    assert accepted.status_code == 200 and accepted.json()["retry_of"] == record["id"]
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        process.stderr.close()
