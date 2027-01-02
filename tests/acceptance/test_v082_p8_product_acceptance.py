"""v0.8.2 P8 end-to-end product acceptance suite covering scenarios E01–E15."""

from __future__ import annotations

from contextlib import AsyncExitStack, closing, contextmanager
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from urllib.request import ProxyHandler, build_opener

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import psutil
import pytest
from starlette.testclient import TestClient
import uvicorn

from memory_hub.api.app import create_app
from memory_hub.api.web import BrowserSessions
from memory_hub.collaboration_models import ExecutionPolicy, LeadRef, TaskSpec
from memory_hub.config import HubConfig
from memory_hub.ingestion.collector import Collector
from memory_hub.ingestion.discovery import DiscoveryManager
from memory_hub.integrations.collaboration_policy import digest, rules_digest, verify_local_grant
from memory_hub.models import Source
from memory_hub.modules.agents.public import (
    DeclarativeJsonlCaptureAdapter,
    build_default_agent_registry,
    validate_declarative_jsonl_config,
)
from memory_hub.modules.handoff.public import (
    UNTRUSTED_HANDOFF_NOTICE,
    build_structured_handoff_use_case,
)
from memory_hub.modules.handoff.domain.packer import pack_handoff_payload, revalidate_binding
from memory_hub.modules.handoff.infrastructure.sqlite_handoff_port import SqliteHandoffPort
from memory_hub.storage import migrations
from memory_hub.storage.store import HubStore
from memory_hub.sync.client import SyncClient


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _grant(project_id: str, action: str, version: int, subject: str):
    sessions = BrowserSessions(SimpleNamespace(port=12345))
    token, session = sessions.exchange(sessions.ticket()["ticket"])
    headers = {
        "host": "127.0.0.1:12345",
        "origin": "http://127.0.0.1:12345",
        "cookie": "mh_session=" + token,
        "x-csrf-token": session["csrf"],
    }
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/ui/collaboration",
        "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
    }
    assert not sessions.authenticate(scope, headers)
    return verify_local_grant(sessions, scope, project_id, action, version, subject)


@contextmanager
def _live_hub(config: HubConfig):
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
        raise RuntimeError("local test server did not start")
    try:
        yield url
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@contextmanager
def _sync_server(db_path: Path, port: int):
    cmd = [sys.executable, "-m", "memory_hub.sync_server", "--database", str(db_path), "serve", "--port", str(port)]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 15
        while proc.poll() is None:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("sync server did not start") from None
                time.sleep(0.05)
        assert proc.poll() is None, proc.stderr.read().decode(errors="replace")
        yield
    finally:
        if sys.platform == "win32" and proc.poll() is None:
            try:
                owned = psutil.Process(proc.pid)
                for child in owned.children(recursive=True):
                    try:
                        child.kill()
                    except psutil.NoSuchProcess:
                        pass
            except psutil.NoSuchProcess:
                pass
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


def _codex_line(role: str, native_id: str, text: str, ts: str = "2027-01-02T00:00:01Z") -> str:
    ctype = "input_text" if role == "user" else "output_text"
    return (
        json.dumps(
            {
                "type": "response_item",
                "timestamp": ts,
                "payload": {
                    "type": "message",
                    "role": role,
                    "id": native_id,
                    "content": [{"type": ctype, "text": text}],
                },
            },
            ensure_ascii=False,
        )
        + "\n"
    )


def _codex_meta(cwd: str, sid: str) -> str:
    return (
        json.dumps(
            {"type": "session_meta", "timestamp": "2027-01-02T00:00:00Z", "payload": {"id": sid, "cwd": cwd}},
            ensure_ascii=False,
        )
        + "\n"
    )


def test_e01_e15_fresh_install_offline_auth_and_bootstrap(tmp_path):
    """E01 (fresh install) + E15 (no network, no account, local auth enforced)."""
    cfg = HubConfig.initialize(tmp_path / "fresh")
    cfg.port = _free_port()
    cfg.save()
    with TestClient(create_app(cfg), base_url=f"http://127.0.0.1:{cfg.port}") as client:
        assert client.get("/health").status_code == 200
        assert client.get("/admin/ready").status_code == 401
        assert client.get("/admin/status").status_code == 401

        read_headers = {"Authorization": f"Bearer {cfg.read_token}"}
        admin_headers = {"Authorization": f"Bearer {cfg.admin_token}"}
        assert client.get("/admin/ready", headers=read_headers).status_code == 403
        assert client.get("/admin/ready", headers=admin_headers).status_code == 200
        assert client.get("/admin/status", headers=read_headers).status_code == 403
        status = client.get("/admin/status", headers=admin_headers)
        assert status.status_code == 200

        ticket_res = client.post("/admin/action", json={"action": "ui_ticket"}, headers=admin_headers)
        assert ticket_res.status_code == 200
        ticket = ticket_res.json()["ticket"]

        origin = f"http://127.0.0.1:{cfg.port}"
        ex = client.post("/api/ui/session", json={"ticket": ticket}, headers={"Origin": origin})
        assert ex.status_code == 200
        assert ex.json()["csrf"]
        boot = client.get("/api/ui/bootstrap")
        assert boot.status_code == 200
        assert boot.json()["projects"] == []


def test_e02_e14_legacy_upgrade_failure_backup_restore_and_config_migration(tmp_path, monkeypatch):
    """E02 (legacy v22 DB & retired config migration) + E14 (migration failure backup & restore)."""
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    db_path = tmp_path / "legacy.sqlite3"
    with monkeypatch.context() as m:
        m.setattr(migrations, "SCHEMA_VERSION", 22)
        with closing(HubStore(db_path)) as old:
            pid = old.create_project("LegacyProj", [str(repo)])
            old.add_message(
                pid, "s1", "codex", "m1", "user", "legacy_upgrade_marker_e02",
                source="fixture", position=0,
            )
            assert old.db.execute("PRAGMA user_version").fetchone()[0] == 22

    # E14: inject failure during v24 migration and confirm pre-upgrade backup recovers data.
    def _boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("injected v24 migration failure")

    with monkeypatch.context() as m:
        m.setitem(migrations.MIGRATIONS, 24, _boom)
        with pytest.raises(sqlite3.OperationalError, match="injected v24 migration failure"):
            HubStore(db_path)

    backups = sorted(tmp_path.glob("pre-v23-*.sqlite3"))
    assert backups, "Expected pre-upgrade backup before failed migration"
    with closing(sqlite3.connect(backups[-1])) as bkp:
        rows = bkp.execute("SELECT text FROM messages").fetchall()
        assert [r[0] for r in rows] == ["legacy_upgrade_marker_e02"]

    # E02: normal upgrade succeeds, fts_meta is populated, and retired config flags are ignored/stripped.
    with closing(HubStore(db_path)) as upgraded:
        assert upgraded.db.execute("PRAGMA user_version").fetchone()[0] == migrations.SCHEMA_VERSION
        assert upgraded.db.execute("SELECT count(*) FROM fts_meta").fetchone()[0] == 1
        assert upgraded.search_context(pid, "legacy_upgrade_marker_e02")["items"]

    cfg = HubConfig.initialize(tmp_path / "cfg")
    cfg_path = cfg.data_dir / "config.json"
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    raw.update(
        targeted_scheduling=False,
        use_adapter_registry=False,
        structured_handoff_experimental=True,
    )
    cfg_path.write_text(json.dumps(raw), encoding="utf-8")
    loaded = HubConfig.load(cfg.data_dir)
    assert set(loaded.deprecated_settings) == {
        "targeted_scheduling", "use_adapter_registry", "structured_handoff_experimental",
    }
    loaded.save()
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    for key in ("targeted_scheduling", "use_adapter_registry", "structured_handoff_experimental"):
        assert key not in saved


def test_e03_e04_e05_e06_e07_sources_custom_multi_agent_search_and_reader(tmp_path):
    """E03 (new sources), E04 (declarative custom), E05 (multi-agent append), E06 (search plan), E07 (reader)."""
    alpha_repo = (tmp_path / "alpha").resolve()
    beta_repo = (tmp_path / "beta").resolve()
    alpha_repo.mkdir()
    beta_repo.mkdir()

    codex_dir = (tmp_path / "codex").resolve()
    claude_dir = (tmp_path / "claude").resolve()
    cursor_dir = (tmp_path / "cursor").resolve()
    ag_dir = (tmp_path / "antigravity").resolve()
    custom_dir = (tmp_path / "custom").resolve()
    for d in (codex_dir, claude_dir, cursor_dir, ag_dir / "conv1", custom_dir):
        d.mkdir(parents=True)

    (codex_dir / "c1.jsonl").write_text(
        _codex_meta(str(alpha_repo), "cs1")
        + _codex_line("user", "cm0", "e05_codex_alpha sharedterm_e06")
        + _codex_line("assistant", "cm1", "e05_codex_reply sharedterm_e06")
        + _codex_line("tool", "cm2", "e07_tool_hidden sharedterm_e06")
        + _codex_line("user", "cm3", "e05_codex_q2 sharedterm_e06")
        + _codex_line("assistant", "cm4", "e05_codex_a2 sharedterm_e06"),
        encoding="utf-8",
    )
    (claude_dir / "cl1.jsonl").write_text(
        json.dumps({"type": "user", "sessionId": "cl-s1", "uuid": "u1", "cwd": str(alpha_repo),
                    "message": {"role": "user", "content": "e05_claude_alpha sharedterm_e06"}}) + "\n",
        encoding="utf-8",
    )
    (cursor_dir / "cu1.jsonl").write_text(
        json.dumps({"role": "user", "cwd": str(beta_repo), "message": {"content": [{"type": "text", "text": "e05_cursor_beta sharedterm_e06"}]}}) + "\n",
        encoding="utf-8",
    )
    (ag_dir / "conv1" / "metadata.json").write_text(json.dumps({"workspace_paths": [str(alpha_repo)]}), encoding="utf-8")
    (ag_dir / "conv1" / "transcript.jsonl").write_text(
        json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "step_index": 0, "content": "e05_antigravity_alpha"}) + "\n",
        encoding="utf-8",
    )
    (custom_dir / "d1.jsonl").write_text(
        json.dumps({"id": "dc1", "session": "ds1", "role": "user", "text": "e04_custom_alpha", "cwd": str(alpha_repo)}) + "\n",
        encoding="utf-8",
    )

    cfg = validate_declarative_jsonl_config({
        "version": 1,
        "agent_id": "custom_decl_p8",
        "name": "Decl P8",
        "source": {
            "format": "jsonl",
            "root": str(custom_dir),
            "routing": "cwd",
            "max_record_bytes": 4194304,
            "max_files": 1000,
        },
        "fields": {
            "session_id": "session",
            "role": "role",
            "text": "text",
            "cwd": "cwd",
            "message_id": "id",
        },
        "roles": {"user": "user", "assistant": "assistant"},
    })
    registry = build_default_agent_registry()
    registry.register_capture(DeclarativeJsonlCaptureAdapter(cfg))

    with closing(HubStore(tmp_path / "multi.sqlite3")) as store:
        alpha_pid = store.create_project("Alpha", [str(alpha_repo)])
        beta_pid = store.create_project("Beta", [str(beta_repo)])
        sources = [
            Source("codex", str(codex_dir), alpha_pid),
            Source("claude", str(claude_dir), alpha_pid),
            Source("cursor", str(cursor_dir), beta_pid),
            Source("antigravity", str(ag_dir), alpha_pid),
            Source("custom_decl_p8", str(custom_dir), alpha_pid),
        ]
        col = Collector(store, sources, registry=registry)
        col.scan_once()

        # Verify distinct agent ingestion and strict project isolation.
        assert store.search_context(alpha_pid, "e05_codex_alpha")["items"]
        assert store.search_context(alpha_pid, "e05_claude_alpha")["items"]
        assert store.search_context(alpha_pid, "e05_antigravity_alpha")["items"]
        assert store.search_context(alpha_pid, "e04_custom_alpha")["items"]
        alpha_leak_check = store.search_context(alpha_pid, "e05_cursor_beta")["items"]
        assert all("e05_cursor_beta" not in item["text"] for item in alpha_leak_check)
        assert any("e05_cursor_beta" in item["text"] for item in store.search_context(beta_pid, "e05_cursor_beta")["items"])

        # E06: query plan uses message_fts + fts_meta integer PK; paged cursor has zero duplicates.
        plan = store.search.decompose(alpha_pid, "sharedterm_e06", limit=2)["explain_query_plan"]
        assert any("fts_meta" in p or "fm USING INTEGER PRIMARY KEY" in p for p in plan), plan
        assert not any("SCAN messages" in p for p in plan), plan

        seen: set[str] = set()
        cursor = None
        for _ in range(5):
            page = store.search_context(
                alpha_pid, "sharedterm_e06", roles=["user", "assistant"], include_archived=False, limit=2, cursor=cursor,
            )
            for item in page["items"]:
                assert item["id"] not in seen
                assert item["role"] != "tool"
                seen.add(item["id"])
            cursor = page.get("next_cursor")
            if not cursor:
                break
        assert len(seen) == 5

        # E07: continuous reader pagination excludes tool messages and has zero gaps/duplicates.
        reader_ids: list[str] = []
        r_cursor = None
        for _ in range(5):
            rpage = store.read_conversation(alpha_pid, "codex:cs1", cursor=r_cursor, limit=2, roles=["user", "assistant"])
            for msg in rpage["items"]:
                assert msg["role"] in ("user", "assistant")
                assert "e07_tool_hidden" not in msg["text"]
                reader_ids.append(msg["id"])
            r_cursor = rpage.get("next_cursor")
            if not r_cursor:
                break
        assert len(reader_ids) == 4
        assert len(set(reader_ids)) == 4


@pytest.mark.asyncio
async def test_e08_e09_mcp_recall_isolation_and_structured_handoff(tmp_path):
    """E08 (authenticated MCP recall scoped strictly to Alpha) + E09 (structured handoff & drift)."""
    cfg = HubConfig.initialize(tmp_path / "mcp_hub")
    cfg.port = _free_port()
    cfg.save()
    with closing(HubStore(cfg.db_path)) as store:
        alpha = store.create_project("Alpha", [str(tmp_path / "alpha")])
        beta = store.create_project("Beta", [str(tmp_path / "beta")])
        store.add_message(alpha, "sa", "codex", "m1", "user", "mcp_alpha_only_e08", source="fix", position=0)
        store.add_message(beta, "sb", "codex", "m2", "user", "mcp_beta_secret_e08", source="fix", position=0)
        hid = store.create_handoff(
            alpha, "Handoff E09", "Carry constraints forward", ["verify tests"], ["a.py"], "claude",
            constraints=["no new deps"], acceptance_criteria=["all green"], git_head="abc123",
        )["id"]
        structured = build_structured_handoff_use_case(store).execute(hid, alpha)
        assert structured["format"] == "structured_v1"
        assert "no new deps" in structured["rendered_text"]
        assert "all green" in structured["rendered_text"]
        assert UNTRUSTED_HANDOFF_NOTICE in structured["rendered_text"]
        handoff_obj = SqliteHandoffPort(store).load_structured_handoff(hid, alpha)
        assert handoff_obj is not None
        revalidated, drift = revalidate_binding(
            handoff_obj,
            current_git_head="def456",
            current_workspace_digest=handoff_obj.binding.workspace_digest,
        )
        assert drift
        stale_payload = pack_handoff_payload(revalidated, drift_reasons=drift)
        assert stale_payload["drift_reasons"]
        assert any("git_head" in reason for reason in stale_payload["drift_reasons"])

    with _live_hub(cfg) as url:
        async with httpx.AsyncClient(trust_env=False) as http:
            assert (await http.post(f"{url}/mcp", json={})).status_code == 401
        async with (
            httpx.AsyncClient(headers={"Authorization": f"Bearer {cfg.read_token}"}, trust_env=False) as http,
            streamable_http_client(f"{url}/mcp", http_client=http) as (reader, writer, _),
        ):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                tools = {t.name for t in (await session.list_tools()).tools}
                assert {"search_context", "read_conversation", "get_handoff"} <= tools
                res = await session.call_tool("search_context", {"project_id": alpha, "query": "mcp_alpha_only_e08"})
                assert "mcp_alpha_only_e08" in res.content[0].text
                leak = await session.call_tool("search_context", {"project_id": alpha, "query": "mcp_beta_secret_e08"})
                assert "mcp_beta_secret_e08" not in leak.content[0].text


def test_e10_e12_e13_collaboration_cancel_revocation_and_crash_recovery(tmp_path):
    """E10 (idempotent cancel + audit), E12 (pause/revocation blocks commits), E13 (half-line + reopen)."""
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    (repo / ".git").mkdir()
    logs = (tmp_path / "logs").resolve()
    logs.mkdir()
    db_path = tmp_path / "e10.sqlite3"

    with closing(HubStore(db_path)) as store:
        pid = store.create_project("CollabProj", [str(repo)])
        policy = ExecutionPolicy(
            str(repo), ("fake",), "local", "model", ("src/a.py",), ("test",), rules_digest(repo, ("src/a.py",))
        )
        store.collaboration.configure_project(pid, policy, _grant(pid, "configure", 0, digest(policy)), 0)
        spec = TaskSpec("fix issue", "pytest", "fake", ("src/a.py",), ("test",), LeadRef("codex"), 1)
        task = store.collaboration.create_task(pid, spec, "e10-req-1")
        approved = store.collaboration.approve_task(
            pid, task["id"], _grant(pid, "approve", task["state_version"], task["id"]), task["state_version"],
        )
        c1 = store.collaboration.request_cancel(pid, task["id"], approved["state_version"])
        assert c1["state"] == "cancelled"
        with pytest.raises(ValueError):
            store.collaboration.request_cancel(pid, task["id"], c1["state_version"])
        events = store.collaboration.list_events(pid, task["id"])["items"]
        assert any(ev["kind"] == "cancelled" or ev["kind"] == "cancel_requested" for ev in events)

        # E12: pause project before commit -> writes blocked.
        dm = DiscoveryManager(store)
        dm.register(pid, "codex", str(logs), include_history=True)
        store.pause(pid, True)
        f1 = logs / "s1.jsonl"
        f1.write_text(_codex_meta(str(repo), "e12s1") + _codex_line("user", "e12m1", "blocked_paused_write"), encoding="utf-8")
        col = Collector(store, dm.sources())
        col.scan_once()
        assert store.db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0

        # Re-enable and run E13: half-line held cleanly, complete line ingested once after reopen.
        store.pause(pid, False)
        f2 = logs / "s2.jsonl"
        full_line = _codex_line("user", "e13m1", "recovery_after_reopen_e13")
        f2.write_text(_codex_meta(str(repo), "e13s1") + full_line[: len(full_line) // 2], encoding="utf-8")
        col2 = Collector(store, [Source("codex", str(logs), pid)])
        col2.scan_once()
        assert not store.search_context(pid, "recovery_after_reopen_e13")["items"]

    with closing(HubStore(db_path)) as reopened:
        with f2.open("ab") as fh:
            fh.write(full_line[len(full_line) // 2 :].encode("utf-8"))
        col3 = Collector(reopened, [Source("codex", str(logs), pid)])
        col3.scan_once()
        hits = reopened.search_context(pid, "recovery_after_reopen_e13")["items"]
        assert len(hits) == 1
        col3.scan_once()
        assert len(reopened.search_context(pid, "recovery_after_reopen_e13")["items"]) == 1


@pytest.mark.asyncio
async def test_e11_dual_peer_sync_idempotency_and_revocation(tmp_path):
    """E11: dual-peer push/pull, idempotent retry, device revocation, no policy sync."""
    server_db = tmp_path / "sync_server.db"
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    code_a = json.loads(
        subprocess.run(
            [sys.executable, "-m", "memory_hub.sync_server", "--database", str(server_db),
             "pair", "--account", "acct-p8"],
            capture_output=True, text=True, check=True, timeout=20,
        ).stdout
    )["pairing_code"]
    code_b = json.loads(
        subprocess.run(
            [sys.executable, "-m", "memory_hub.sync_server", "--database", str(server_db),
             "pair", "--account", "acct-p8"],
            capture_output=True, text=True, check=True, timeout=20,
        ).stdout
    )["pairing_code"]

    with _sync_server(server_db, port):
        async with AsyncExitStack() as stack:
            hub_a = stack.enter_context(closing(HubStore(tmp_path / "a" / "hub.db")))
            client_a = SyncClient(hub_a, base_url, "pending-enrollment", allow_loopback_http=True)
            stack.push_async_callback(client_a.aclose)
            await client_a.enroll(code_a)

            hub_b = stack.enter_context(closing(HubStore(tmp_path / "b" / "hub.db")))
            client_b = SyncClient(hub_b, base_url, "pending-enrollment", allow_loopback_http=True)
            stack.push_async_callback(client_b.aclose)
            await client_b.enroll(code_b)

            proj_a = hub_a.create_project("ProjA", [])
            proj_b = hub_b.create_project("ProjB", [])
            gid = await client_a.resolve_project("shared", "repo")
            client_a.enable_project(proj_a, gid)
            client_b.enable_project(proj_b, await client_b.resolve_project("shared", "repo"))

            hub_a.add_message(proj_a, "s1", "codex", "k1", "user", "sync_peer_msg_e11", source="fix", position=0)
            res_a = await client_a.sync_once()
            assert res_a.error is None
            res_b = await client_b.sync_once()
            assert res_b.error is None
            assert hub_b.search_context(proj_b, "sync_peer_msg_e11")["items"]
            # Local collaboration policies never replicate.
            assert hub_b.db.execute("SELECT count(*) FROM collaboration_projects").fetchone()[0] == 0

            # Idempotent retry does not duplicate.
            assert (await client_b.sync_once()).error is None
            assert len(hub_b.search_context(proj_b, "sync_peer_msg_e11")["items"]) == 1
            dev_b_id = hub_b.local_device_id
            token_b = client_b.token

    # Revoke peer B offline, restart server, and verify peer B's previously valid token is rejected.
    rev = subprocess.run(
        [sys.executable, "-m", "memory_hub.sync_server", "--database", str(server_db), "revoke", dev_b_id],
        capture_output=True, text=True, timeout=20,
    )
    assert rev.returncode == 0, rev.stderr
    with _sync_server(server_db, port):
        async with AsyncExitStack() as stack:
            hub_b2 = stack.enter_context(closing(HubStore(tmp_path / "b" / "hub.db")))
            client_b2 = SyncClient(hub_b2, base_url, token_b, allow_loopback_http=True)
            stack.push_async_callback(client_b2.aclose)
            res_revoked = await client_b2.sync_once()
            assert res_revoked.error == "authentication"
