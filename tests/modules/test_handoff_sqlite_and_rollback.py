"""Tests for SQLite v23 structured handoff persistence, drift checks, scoping, and MCP rollback."""

from __future__ import annotations

from contextlib import closing, contextmanager
import json
import socket
import threading
import time
from urllib.request import ProxyHandler, build_opener

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import pytest
import uvicorn

from memory_hub.api.app import create_app
from memory_hub.config import HubConfig
from memory_hub.modules.handoff.public import (
    EvidenceItem,
    RequirementVersion,
    SqliteHandoffPort,
    StructuredHandoff,
    WorkspaceBinding,
    build_batch_evidence_use_case,
    build_structured_handoff_use_case,
)
from memory_hub.storage import migrations
from memory_hub.storage.store import HubStore


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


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
        raise RuntimeError("test server did not start")
    try:
        yield url
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _make_structured(handoff_id: str, project_id: str, msg_id: str) -> StructuredHandoff:
    return StructuredHandoff(
        handoff_id=handoff_id,
        project_id=project_id,
        from_tool="codex",
        to_tool="claude",
        title="Fix watcher rescan",
        original_requirement_ref=msg_id,
        requirements=(
            RequirementVersion(1, "Keep pending rescans.", msg_id),
            RequirementVersion(2, "Keep pending and scheduled; do not add threads.", msg_id, supersedes=1),
        ),
        constraints=("Do NOT add threads", "Keep stop() final"),
        acceptance_criteria=("All hidden tests pass",),
        progress=("Root cause localized",),
        next_steps=("Preserve flags in update_roots",),
        verified_facts=(EvidenceItem("fact", "update_roots clears pending", (msg_id,), "codex"),),
        hypotheses=(EvidenceItem("hypothesis", "Maybe debounce timer drifts", (), "codex"),),
        decisions=(EvidenceItem("decision", "Keep single-threaded scheduler", (msg_id,), "codex"),),
        failed_attempts=(EvidenceItem("failed_attempt", "Keeping only pending dropped scheduled", (msg_id,), "codex"),),
        unknowns=(EvidenceItem("unknown", "macOS polling overhead unmeasured", (), "codex"),),
        files=("watcher.py",),
        binding=WorkspaceBinding(project_id, "sha256:base", git_head="head-1", branch="main"),
    )


def test_v22_to_v23_migration_creates_backup_and_reopens(tmp_path, monkeypatch):
    db_path = tmp_path / "hub.sqlite3"
    with monkeypatch.context() as m:
        m.setattr(migrations, "SCHEMA_VERSION", 22)
        with closing(HubStore(db_path)) as legacy:
            pid = legacy.create_project("LegacyProj", [])
            hid = legacy.create_handoff(pid, "Old", "Summary", ["step"], ["a.py"], "claude")["id"]
            assert legacy.db.execute("PRAGMA user_version").fetchone()[0] == 22

    with closing(HubStore(db_path)) as upgraded:
        assert upgraded.db.execute("PRAGMA user_version").fetchone()[0] == 23
        assert upgraded.get_handoff(hid, project_id=pid)["summary"] == "Summary"
        tables = {
            row[0] for row in upgraded.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "structured_handoffs" in tables
    assert list(tmp_path.glob("pre-v23-*.sqlite3"))

    with closing(HubStore(db_path)) as reopened:
        assert reopened.db.execute("PRAGMA user_version").fetchone()[0] == 23


def test_sqlite_handoff_roundtrip_scoping_drift_and_batch_evidence(tmp_path):
    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        proj_a = store.create_project("Alpha", [])
        proj_b = store.create_project("Beta", [])
        msg_a = store.add_message(proj_a, "s1", "codex", "m1", "user", "alpha evidence body", source="fix", position=0)
        msg_b = store.add_message(proj_b, "s2", "codex", "m2", "user", "beta secret body", source="fix", position=0)
        hid_a = store.create_handoff(proj_a, "Fix watcher", "Legacy summary", ["step"], ["watcher.py"], "claude")["id"]

        port = SqliteHandoffPort(store)
        sh = _make_structured(hid_a, proj_a, msg_a)
        port.save_structured_handoff(sh)

        # Cross-project attach/read must fail.
        wrong_proj = _make_structured(hid_a, proj_b, msg_b)
        with pytest.raises(ValueError, match="handoff not found"):
            port.save_structured_handoff(wrong_proj)
        assert port.load_structured_handoff(hid_a, proj_b) is None

        # Drift probe flips workspace-dependent facts to stale.
        drifted_uc = build_structured_handoff_use_case(
            store,
            experimental_enabled=True,
            workspace_probe=lambda pid, tid: {"git_head": "head-2", "workspace_digest": "sha256:moved"},
        )
        packed = drifted_uc.execute(hid_a, proj_a, max_chars=4000)
        assert packed["format"] == "structured_v1"
        assert "git_head_changed" in packed["drift_reasons"]
        assert "workspace_digest_changed" in packed["drift_reasons"]
        assert msg_a in packed["stale_evidence_refs"]
        assert "[STALE:" in packed["rendered_text"]

        # Batch evidence query must return proj_a message and treat proj_b message as missing.
        batch = build_batch_evidence_use_case(store).execute(proj_a, hid_a, [msg_a, msg_b])
        assert [item["ref"] for item in batch["items"]] == [msg_a]
        assert batch["items"][0]["text"] == "alpha evidence body"
        assert batch["missing_refs"] == [msg_b]

        # Paused project fails closed.
        store.pause(proj_a)
        with pytest.raises(ValueError):
            drifted_uc.execute(hid_a, proj_a)
        with pytest.raises(ValueError):
            build_batch_evidence_use_case(store).execute(proj_a, hid_a, [msg_a])


@pytest.mark.asyncio
async def test_mcp_structured_handoff_rollback_switch(tmp_path):
    config = HubConfig.initialize(tmp_path / "hub")
    config.port = _free_port()
    config.save()

    # Default config promotes structured handoff to enabled (v0.8.1 default).
    assert config.structured_handoff_enabled is True
    assert config.structured_handoff_experimental is True
    assert HubConfig.load(config.data_dir).structured_handoff_enabled is True

    with closing(HubStore(config.db_path)) as store:
        pid = store.create_project("Demo", [])
        msg_id = store.add_message(pid, "s1", "codex", "m1", "user", "req text", source="fix", position=0)
        hid = store.create_handoff(pid, "Fix", "Legacy G3 summary", ["step"], ["a.py"], "claude")["id"]
        # Legacy row without structured_handoffs record still synthesizes on read when enabled.
        legacy_hid = store.create_handoff(pid, "LegacyOnly", "Old summary", ["check"], ["b.py"], "cursor")["id"]
        store.db.execute("DELETE FROM structured_handoffs WHERE handoff_id=?", (legacy_hid,))
        store.db.commit()
        SqliteHandoffPort(store).save_structured_handoff(_make_structured(hid, pid, msg_id))

    with _live_hub(config) as url:
        async with (
            httpx.AsyncClient(headers={"Authorization": f"Bearer {config.read_token}"}, trust_env=False) as http,
            streamable_http_client(f"{url}/mcp", http_client=http) as (reader, writer, _),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            # Default: structured handoff returned automatically.
            on = await session.call_tool("get_structured_handoff", {"handoff_id": hid, "project_id": pid})
            assert not on.isError
            on_data = json.loads(on.content[0].text)
            assert on_data["format"] == "structured_v1"
            assert on_data["supports_mcp"] is True
            assert on_data["mcp_evidence_queries"][0]["tool"] == "batch_read_handoff_evidence"

            # Default get_handoff includes structured payload alongside legacy keys.
            gh = await session.call_tool("get_handoff", {"handoff_id": hid, "project_id": pid})
            assert not gh.isError
            gh_data = json.loads(gh.content[0].text)
            assert gh_data["summary"] == "Legacy G3 summary"
            assert gh_data["structured"]["format"] == "structured_v1"

            # Pre-v0.8.1 legacy row without structured_handoffs row synthesizes cleanly.
            syn = await session.call_tool("get_structured_handoff", {"handoff_id": legacy_hid, "project_id": pid})
            assert not syn.isError
            syn_data = json.loads(syn.content[0].text)
            assert syn_data["format"] == "structured_v1"
            assert syn_data["synthesized_from_legacy"] is True

            batch = await session.call_tool(
                "batch_read_handoff_evidence",
                {"project_id": pid, "handoff_id": hid, "evidence_refs": [msg_id]},
            )
            assert not batch.isError
            assert json.loads(batch.content[0].text)["items"][0]["text"] == "req text"

            # Rollback: disabling structured_handoff_enabled restores legacy G3 behavior.
            config.structured_handoff_enabled = False
            off = await session.call_tool("get_structured_handoff", {"handoff_id": hid, "project_id": pid})
            assert not off.isError
            off_data = json.loads(off.content[0].text)
            assert off_data["experimental_disabled"] is True
            assert off_data["fallback"] == "legacy_g3"
            assert off_data["handoff"]["summary"] == "Legacy G3 summary"
            gh_off = await session.call_tool("get_handoff", {"handoff_id": hid, "project_id": pid})
            assert "structured" not in json.loads(gh_off.content[0].text)
