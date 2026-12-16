import json
from memory_hub.ingestion.collector import Collector
from memory_hub.models import Source
from tests.integrations.test_task_workspace import repo  # noqa: F401
from memory_hub.ingestion.task_sessions import resolve_task_session


def test_exact_binding_and_no_parent_route(repo, tmp_path):  # noqa: F811
    r = repo
    path = r.create()
    r.c.start_attempt(r.p, r.key, "initial", 1, "epoch")
    r.c.bind_session(r.p, r.key, "fake", "native", None, r.w.id)
    assert resolve_task_session(r.hub, "fake", "native", str(path))["task_id"] == r.key
    assert not resolve_task_session(r.hub, "fake", "wrong", str(path))
    assert not resolve_task_session(r.hub, "fake", "native", str(path.parent))


def test_stream_and_discovery_link_once(repo, tmp_path):  # noqa: F811
    from memory_hub.ingestion.discovery import DiscoveryManager
    from memory_hub.collaboration_models import ExecutionPolicy, TaskSpec, LeadRef, RunnerEvent
    from memory_hub.integrations.collaboration_policy import digest
    from tests.storage.test_collaboration import grant, approved

    r = repo
    policy = ExecutionPolicy(**dict(r.c.policy(r.p)["policy"], allowed_runners=("claude",)))
    r.c.configure_project(r.p, policy, grant(r.p, "configure", 1, digest(policy)), 1)
    t = approved(r.c, r.p, TaskSpec("change", "inspect", "claude", ("a",), (), LeadRef("lead"), 2))
    k = t["id"]
    r.c.claim_task(r.p, k, t["state_version"], "epoch")
    w = r.m.create_workspace(r.p, k)
    a = r.c.begin_execution(r.p, k, "epoch", 1, w.id)
    r.c.record_session(r.p, k, a["id"], "sess", "model", True)
    r.c.runner_event(r.p, k, RunnerEvent(a["id"], "msg:0", 1, "assistant", "visible"))
    logs = tmp_path / "logs"
    logs.mkdir()
    log = logs / "sess.jsonl"
    row = dict(
        type="assistant",
        sessionId="sess",
        uuid="msg",
        cwd=str(w.path),
        message=dict(role="assistant", content="visible"),
    )
    log.write_text(json.dumps(row) + "\n")
    other = r.hub.create_project("other", [])
    Collector(r.hub, [Source("claude", str(log), other, project_filter=(other,))]).scan_once()
    assert r.hub.status()["messages"] == 0
    discovery = DiscoveryManager(r.hub)
    discovery.register(r.p, "claude", str(logs), include_history=True)
    collector = Collector(r.hub, [], discovery=discovery)
    collector.scan_once()
    collector.scan_once()
    assert r.hub.status()["messages"] == 1
    assert r.hub.read_conversation(r.p, "claude:sess")["items"][0]["text"] == "visible"
    links = r.hub.db.execute("SELECT * FROM collaboration_source_links").fetchall()
    assert len(links) == 1 and links[0]["event_seq"] and links[0]["task_id"] == k
    assert r.hub.resolve_project(str(w.path)) is None
