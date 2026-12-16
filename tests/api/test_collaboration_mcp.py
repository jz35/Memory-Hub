import json
import pytest
from starlette.testclient import TestClient
from memory_hub.api.app import create_app
from memory_hub.config import HubConfig
from memory_hub.storage.store import HubStore
from tests.api.test_web import BASE, login
from tests.storage.test_collaboration import setup_project
from tests.integrations.test_collaboration_worker import Fake


def call(client, cfg, name, args, token=None):
    headers = {"Authorization": "Bearer " + cfg.read_token, "Accept": "application/json, text/event-stream"}
    if token:
        headers["X-Memory-Hub-Lead"] = token
    response = client.post(
        "/mcp",
        headers=headers,
        json=dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name=name, arguments=args)),
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


def payload(result):
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


@pytest.fixture
def service(tmp_path):
    cfg = HubConfig.initialize(tmp_path / "data")
    hub = HubStore(cfg.db_path)
    p, _ = setup_project(hub, tmp_path / "project")
    hub.close()
    app = create_app(cfg)
    with TestClient(app, base_url=BASE) as client:
        runtime = app.app.state.runtime
        runtime.collaboration_worker.registry.register(Fake())
        runtime.collaboration_loop.notifications.send = lambda *a: None
        headers, _ = login(client, cfg)

        def local(operation, **options):
            return client.post(
                "/api/ui/collaboration",
                headers=headers,
                json=dict(project_id=p, operation=operation, **options),
            )

        yield client, cfg, p, local, runtime


def proposal(p, lead):
    return dict(
        project_id=p,
        request_id="req-" + lead,
        spec=dict(
            goal="inspect",
            acceptance="describe",
            worker_runner="fake",
            allowed_paths=["src/a.py"],
            allowed_commands=[],
            lead_ref=dict(lead_tool=lead),
            policy_revision=1,
            readonly=True,
        ),
    )


@pytest.mark.parametrize("lead", ["codex", "cursor", "claude"])
def test_transport_credential_scope_and_wait(service, lead):
    client, cfg, p, local, runtime = service
    args = proposal(p, lead)
    agents = payload(call(client, cfg, "list_available_agents", {"project_id": p}))
    assert [w["name"] for w in agents["workers"]] == ["fake"]
    assert call(client, cfg, "list_available_agents", {"project_id": "unknown"})["isError"]
    token = local("issue_lead", label=lead).json()["token"]
    assert call(client, cfg, "start_task", args)["isError"]
    assert payload(call(client, cfg, "start_task", dict(args, approved=True), token))["state"] == "proposed"
    t = payload(call(client, cfg, "start_task", args, token))
    assert t["state"] == "proposed" and not runtime.collaboration_worker.jobs
    assert payload(call(client, cfg, "start_task", args, token))["id"] == t["id"]
    scope = dict(project_id=p, task_id=t["id"])
    assert token not in str(payload(call(client, cfg, "get_task", scope)))
    result = payload(call(client, cfg, "get_task_result", scope))
    assert result["state"] == "proposed" and result["evidence_refs"] == {}
    assert call(client, cfg, "get_task_result", dict(scope, project_id="missing"))["isError"]
    wait = payload(
        call(client, cfg, "wait_task", dict(scope, expected_version=t["state_version"], timeout_s=0))
    )
    assert wait["timed_out"] and wait["resume_version"] == t["state_version"]
    other = local("issue_lead", label="other").json()["token"]
    cancel = dict(scope, expected_version=t["state_version"])
    assert call(client, cfg, "cancel_task", cancel, other)["isError"]
    assert payload(call(client, cfg, "cancel_task", cancel, token))["state"] == "cancelled"
    assert not payload(call(client, cfg, "wait_task", dict(cancel, timeout_s=1)))["timed_out"]
    assert call(client, cfg, "get_task", dict(scope, project_id="missing"))["isError"]
    assert token not in str(runtime.last_mcp_call)
    assert token not in str(local("status").json())


def test_full_transport_git_and_local_approval(service, tmp_path):
    import sys
    from memory_hub.collaboration_models import ExecutionPolicy
    from memory_hub.integrations.collaboration_policy import digest, rules_digest
    from memory_hub.integrations.worker_runner import RunnerCapabilities
    from tests.integrations.test_collaboration_loop import Writer
    from tests.integrations.test_task_workspace import git
    from tests.storage.test_collaboration import grant

    class OtherWriter(Writer):
        def capabilities(self):
            return RunnerCapabilities("other", False)

    client, cfg, p, local, runtime = service
    root = tmp_path / "project"
    git(root, "init", "-q", "-b", "main")
    git(root, "commit", "--allow-empty", "-qm", "init")
    runtime.collaboration_worker.registry.register(OtherWriter())
    paths = ("demo.py",)
    policy = ExecutionPolicy(
        str(root),
        ("other",),
        "profile",
        "model",
        paths,
        ("syntax",),
        rules_digest(root, paths),
        command_argv=(("syntax", (sys.executable, "-I", "-S", "-m", "py_compile", "demo.py")),),
    )
    runtime.store.collaboration.configure_project(p, policy, grant(p, "configure", 1, digest(policy)), 1)
    token = local("issue_lead", label="cursor").json()["token"]
    args = proposal(p, "cursor")
    args["spec"].update(
        allowed_paths=list(paths),
        allowed_commands=["syntax"],
        readonly=False,
        policy_revision=2,
        worker_runner="other",
    )
    t = payload(call(client, cfg, "start_task", args, token))
    scope = dict(project_id=p, task_id=t["id"])
    spec = dict(args["spec"], goal="change")
    revised = payload(
        call(client, cfg, "revise_task", dict(scope, spec=spec, expected_version=t["state_version"]), token)
    )
    assert revised["revision"] == 2 and revised["state"] == "proposed"
    assert local("approve", task_id=t["id"], expected_version=t["state_version"]).status_code == 400
    t = local("approve", task_id=t["id"], expected_version=revised["state_version"]).json()
    for verdict in ("changes_requested", "approved"):
        for _ in range(20):
            t = payload(
                call(client, cfg, "wait_task", dict(scope, expected_version=t["state_version"], timeout_s=3))
            )
            if t["review_state"] == "pending" or t["wait_reason"]:
                break
        assert t["review_state"] == "pending", t
        refs = t["evidence_refs"]
        diff = payload(call(client, cfg, "read_task_evidence", dict(scope, evidence_id=refs["diff"])))
        assert "demo.py" in diff["text"]
        review = dict(
            scope,
            expected_version=t["state_version"],
            revision=2,
            review_id=verdict,
            attempt_id=t["attempt_id"],
            code_digest=t["code_digest"],
            verdict=verdict,
            findings="issues",
            validation_refs=list(refs.values()),
        )
        assert call(client, cfg, "submit_review", dict(review, revision=1), token)["isError"]
        t = payload(call(client, cfg, "submit_review", review, token))
    assert (root / "demo.py").read_text() == "x = 2\n"
    assert t["integration_state"] == "applied_validated"
    final = dict(
        scope,
        expected_version=t["state_version"],
        integration_id=t["integration_id"],
        code_digest=t["code_digest"],
        summary="done",
    )
    assert payload(call(client, cfg, "confirm_task_complete", final, token))["state"] == "completed"
    assert payload(call(client, cfg, "list_tasks", dict(project_id=p)))["items"][0]["column"] == "已完成"


def test_batch_mcp_and_revocation(service, monkeypatch):
    import time
    from memory_hub.collaboration_models import ExecutionPolicy
    from memory_hub.integrations.collaboration_policy import digest
    from tests.storage.test_collaboration import grant

    client, cfg, p, local, runtime = service
    monkeypatch.setattr(runtime.store.collaboration, "runnable", lambda: [])
    issued = local("issue_lead", label="cursor").json()
    token = issued["token"]
    c = runtime.store.collaboration
    policy = ExecutionPolicy(**dict(c.policy(p)["policy"], mode="autonomous", preapproved=True,
                                    approved_lead_digest=digest([p, token]), expires_at=int(time.time()) + 3600))
    c.configure_project(p, policy, grant(p, "configure", 1, digest(policy)), 1)
    args = proposal(p, "cursor")
    args["spec"]["policy_revision"] = 2
    args["children"] = [dict(spec=args["spec"], budget_seconds=100)]
    assert call(client, cfg, "delegate_subtask", args)["isError"]
    group = payload(call(client, cfg, "delegate_subtask", args, token))
    assert payload(call(client, cfg, "delegate_subtask", args, token)) == group
    scope = dict(project_id=p, root_task_id=group["root_task_id"])
    assert payload(call(client, cfg, "list_subtasks", scope))["items"][0]["state"] == "authorized"
    assert local("revoke_lead", lead_id=issued["id"]).status_code == 200
    assert call(client, cfg, "delegate_subtask", args, token)["isError"]
    assert payload(call(client, cfg, "list_subtasks", scope))["items"][0]["wait_reason"] == "lead_revoked"
