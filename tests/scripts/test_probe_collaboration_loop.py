"""Synthetic approval only. Neither Claude Code nor desktop notifications run here."""
import asyncio
from pathlib import Path
import sys

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
try:
    import probe_collaboration_loop as loop
    import probe_collaboration_client as client
finally:
    sys.path.pop(0)


@pytest.mark.parametrize("approve", [False, True])
async def test_network_round_trip(tmp_path, approve):
    release = asyncio.Event()
    notices = []

    async def worker():
        await release.wait()
        return {"passed": True, "diff": "synthetic"}

    async def notify():
        notices.append(1)
        return "mock"

    hub = loop.Probe(tmp_path, worker, notify)
    async with loop.serve(hub), client.connect(hub) as call:
        await client.preflight(hub, call)
        assert hub.starts == 0
        async with httpx.AsyncClient(base_url=hub.base, trust_env=False) as ui:
            ticket = hub.browser.ticket()["ticket"]
            headers = {"origin": hub.base}
            reply = await ui.post("/api/ui/session", json={"ticket": ticket}, headers=headers)
            assert reply.status_code == 200
            assert (await ui.post("/api/ui/session", json={"ticket": ticket}, headers=headers)).status_code == 401
            path = "/api/ui/p03/" + ("approve" if approve else "reject")
            assert (await ui.post(path, headers=headers)).status_code == 403
            headers["x-csrf-token"] = reply.json()["csrf"]
            assert (await ui.post(path, headers=headers)).status_code == 200
            assert (await ui.post(path, headers=headers)).status_code == 200
            if not approve:
                assert hub.state == "rejected" and hub.starts == 0
                assert (await ui.post("/api/ui/p03/approve", headers=headers)).status_code == 409
                return
        assert (await call("wait_task", task_id=hub.id, timeout_s=0.1))["timeout"]
        release.set()
        assert (await call("wait_task", task_id=hub.id, timeout_s=5))["state"] == "review"
        assert notices == [1] and hub.starts == 1
        evidence = await call("read_task_evidence", task_id=hub.id)
        assert evidence["diff"] == "synthetic"
        with pytest.raises(ValueError):
            await call("submit_review", task_id=hub.id, digest="wrong", verdict="approved")
        with pytest.raises(ValueError):
            await call("get_task", task_id="another")
        for _ in range(2):
            status = await call("submit_review", task_id=hub.id, digest=evidence["digest"], verdict="approved")
            assert status["state"] == "reviewed"
        assert notices == [1] and hub.starts == 1


def test_no_live_by_default(monkeypatch):
    monkeypatch.setattr(client, "experiment", lambda *a: pytest.fail("unexpected launch"))
    assert client.main([]) == 0
