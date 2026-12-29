"""End-to-end P4 acceptance tests: device-level onboarding, revocation, and 5-capability UI state."""

from contextlib import closing
import json

from starlette.testclient import TestClient

from memory_hub.api.app import create_app
from memory_hub.config import HubConfig
from memory_hub.ingestion.collector import Collector
from memory_hub.models import Source
from memory_hub.storage.store import HubStore


def _codex_line(kind: str, payload: dict) -> str:
    return json.dumps({"type": kind, "payload": payload}, ensure_ascii=False) + "\n"


def _admin_headers(cfg: HubConfig) -> dict[str, str]:
    return {"Authorization": f"Bearer {cfg.admin_token}"}


def test_device_source_multi_project_restart_unassigned_and_revocation(tmp_path):
    data_dir = tmp_path / "data"
    cfg = HubConfig.initialize(data_dir)
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_paused = tmp_path / "proj_paused"
    proj_unauth = tmp_path / "proj_unauth"
    src_dir = tmp_path / "shared_codex"
    for d in (proj_a, proj_b, proj_paused, proj_unauth, src_dir):
        d.mkdir()

    # 1. Enable one device-level source (project_id=None) and register 2 authorized + 1 paused projects.
    with TestClient(create_app(cfg), base_url="http://127.0.0.1:8765") as client:
        hdr = _admin_headers(cfg)
        pa = client.post(
            "/admin/action", json={"action": "project_add", "name": "Alpha", "paths": [str(proj_a)]}, headers=hdr
        ).json()["id"]
        pb = client.post(
            "/admin/action", json={"action": "project_add", "name": "Beta", "paths": [str(proj_b)]}, headers=hdr
        ).json()["id"]
        pp = client.post(
            "/admin/action", json={"action": "project_add", "name": "Paused", "paths": [str(proj_paused)]}, headers=hdr
        ).json()["id"]
        client.post("/admin/action", json={"action": "pause", "project_id": pp}, headers=hdr)

        res = client.post(
            "/admin/action",
            json={"action": "source_add", "tool": "codex", "path": str(src_dir), "project_id": None},
            headers=hdr,
        )
        assert res.status_code == 200

        # Write sessions for Alpha, Beta, Paused, and Unauthorized project.
        (src_dir / "alpha.jsonl").write_text(
            _codex_line("session_meta", {"id": "sa", "cwd": str(proj_a)})
            + _codex_line(
                "response_item",
                {"type": "message", "role": "user", "id": "a1", "content": [{"type": "input_text", "text": "alphaunique"}]},
            ),
            encoding="utf-8",
        )
        (src_dir / "beta.jsonl").write_text(
            _codex_line("session_meta", {"id": "sb", "cwd": str(proj_b)})
            + _codex_line(
                "response_item",
                {"type": "message", "role": "user", "id": "b1", "content": [{"type": "input_text", "text": "betaunique"}]},
            ),
            encoding="utf-8",
        )
        (src_dir / "paused.jsonl").write_text(
            _codex_line("session_meta", {"id": "sp", "cwd": str(proj_paused)})
            + _codex_line(
                "response_item",
                {"type": "message", "role": "user", "id": "p1", "content": [{"type": "input_text", "text": "pausedunique"}]},
            ),
            encoding="utf-8",
        )
        (src_dir / "unauth.jsonl").write_text(
            _codex_line("session_meta", {"id": "su", "cwd": str(proj_unauth)})
            + _codex_line(
                "response_item",
                {"type": "message", "role": "user", "id": "u1", "content": [{"type": "input_text", "text": "unauthunique"}]},
            ),
            encoding="utf-8",
        )
        assert client.post("/admin/action", json={"action": "scan"}, headers=hdr).status_code == 200

        # Verify UI state exposes device_sources and 5-capability matrix
        ticket = client.post("/admin/action", json={"action": "ui_ticket"}, headers=hdr).json()["ticket"]
        ui_hdr = {"Origin": "http://127.0.0.1:8765"}
        sess = client.post("/api/ui/session", json={"ticket": ticket}, headers=ui_hdr).json()
        assert sess["csrf"]
        state = client.get("/api/ui/state").json()
        assert len(state["device_sources"]) == 1
        assert state["device_sources"][0]["tool"] == "codex"
        assert state["device_sources"][0]["enabled"] is True

        caps_a = {row["agent_id"]: row for row in state["agent_capabilities"][pa]}
        assert set(caps_a["codex"]["capabilities"]) == {"capture", "recall", "handoff", "execute", "review"}
        assert caps_a["codex"]["capabilities"]["capture"]["effective"] is True
        assert caps_a["codex"]["capabilities"]["execute"]["reason"] == "collaboration_disabled"
        assert caps_a["antigravity"]["experimental"] is False
        assert caps_a["antigravity"]["capabilities"]["capture"]["reason"] == "source_not_configured"
        assert caps_a["antigravity"]["capabilities"]["recall"]["effective"] is True
        assert caps_a["antigravity"]["capabilities"]["handoff"]["effective"] is True

        caps_p = {row["agent_id"]: row for row in state["agent_capabilities"][pp]}
        assert caps_p["codex"]["capabilities"]["capture"]["reason"] == "project_paused"

        # 2. Revoke device-level source -> stops new ingestion immediately
        tog = client.post(
            "/admin/action",
            json={"action": "source_toggle", "tool": "codex", "path": str(src_dir), "enabled": False},
            headers=hdr,
        )
        assert tog.status_code == 200 and tog.json()["enabled"] is False
        with (src_dir / "alpha.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(
                _codex_line(
                    "response_item",
                    {
                        "type": "message",
                        "role": "assistant",
                        "id": "a2-after-revoke",
                        "content": [{"type": "output_text", "text": "alpha_after_revoke"}],
                    },
                )
            )
        assert client.post("/admin/action", json={"action": "scan"}, headers=hdr).status_code == 200

        state_after = client.get("/api/ui/state").json()
        caps_after = {row["agent_id"]: row for row in state_after["agent_capabilities"][pa]}
        assert caps_after["codex"]["capabilities"]["capture"]["effective"] is False
        assert caps_after["codex"]["capabilities"]["capture"]["reason"] == "source_paused"

        # Re-enable source and verify resume picks up appended message cleanly
        assert client.post(
            "/admin/action",
            json={"action": "source_toggle", "tool": "codex", "path": str(src_dir), "enabled": True},
            headers=hdr,
        ).status_code == 200
        assert client.post("/admin/action", json={"action": "scan"}, headers=hdr).status_code == 200

        # Remove via source_revoke(remove=True)
        rev = client.post(
            "/admin/action",
            json={"action": "source_revoke", "tool": "codex", "path": str(src_dir), "remove": True},
            headers=hdr,
        )
        assert rev.status_code == 200 and rev.json()["removed"] is True
        assert client.get("/api/ui/state").json()["device_sources"] == []

    # 3. Verify persistence & restart resume with zero cross-project/unauthorized/paused leakage
    with closing(HubStore(cfg.db_path)) as hub:
        assert any("alphaunique" in h["text"] for h in hub.search_context(pa, "alphaunique")["items"])
        assert any("alpha_after_revoke" in h["text"] for h in hub.search_context(pa, "alpha_after_revoke")["items"])
        assert any("betaunique" in h["text"] for h in hub.search_context(pb, "betaunique")["items"])
        assert hub.search_context(pa, "betaunique")["items"] == []
        assert hub.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pp,)).fetchone()[0] == 0
        assert hub.db.execute("SELECT count(*) FROM messages WHERE text LIKE '%unauthunique%'").fetchone()[0] == 0

        # Reopen Collector after simulated restart and append again -> zero duplicates
        with (src_dir / "beta.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(
                _codex_line(
                    "response_item",
                    {
                        "type": "message",
                        "role": "assistant",
                        "id": "b2-restart",
                        "content": [{"type": "output_text", "text": "beta_after_restart"}],
                    },
                )
            )
        Collector(hub, [Source("codex", str(src_dir))]).scan_once()
        b_rows = hub.db.execute(
            "SELECT text FROM messages WHERE project_id=? ORDER BY position, seq", (pb,)
        ).fetchall()
        assert [r[0] for r in b_rows] == ["betaunique", "beta_after_restart"]
