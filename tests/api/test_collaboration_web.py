from tests.api.test_collaboration_mcp import service, call, proposal, payload  # noqa: F401


def test_local_only_and_revocation(service):  # noqa: F811
    client, cfg, p, local, runtime = service
    assert (
        client.post("/api/ui/collaboration", json={"project_id": p, "operation": "issue_lead"}).status_code
        == 403
    )
    issued = local("issue_lead", label="primary").json()
    t = payload(call(client, cfg, "start_task", proposal(p, "lead"), issued["token"]))
    assert local("approve", task_id=t["id"], expected_version=999).status_code == 400
    assert local("revoke_lead", lead_id=issued["id"]).status_code == 200
    assert call(
        client,
        cfg,
        "cancel_task",
        dict(project_id=p, task_id=t["id"], expected_version=t["state_version"]),
        issued["token"],
    )["isError"]
    assert (
        local("cancel", task_id=t["id"], expected_version=t["state_version"]).json()["state"] == "cancelled"
    )


def test_preview_no_secret_or_unapproved_command(service, monkeypatch):  # noqa: F811
    from memory_hub.api import collaboration_web

    client, cfg, p, local, runtime = service
    env = {
        "ANTHROPIC_MODEL": "demo",
        "ANTHROPIC_AUTH_TOKEN": "private-test-key",
        "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
    }
    monkeypatch.setattr(collaboration_web, "local_profile", lambda: env)
    root = runtime.store.collaboration.policy(p)["policy"]["registered_root"]
    args = dict(root=root, paths=["a.py"], checks=["a.py"], expected_revision=1)
    preview = local("preview", **args).json()
    assert "private-test-key" not in str(preview) and preview["model"] == "demo"
    assert local("configure", **args, preview_digest="wrong").status_code == 400
    assert local("configure", **args, preview_digest=preview["digest"]).status_code == 200
    assert local("preview", root=root, paths=["../a"], checks=[]).status_code == 400


def test_board_scoped_pages_and_read_only_details(service):  # noqa: F811
    client, cfg, p, local, runtime = service
    store = runtime.store
    other = store.create_project("other", [])
    token = local("issue_lead", label="primary").json()["token"]
    tasks = [payload(call(client, cfg, "start_task", proposal(p, name), token)) for name in ("alpha", "beta")]

    def read(name, **fields):
        return client.get("/api/ui/collaboration-" + name, params={"project_id": p, **fields})

    assert client.get("/api/ui/collaboration-tasks").status_code == 400
    assert read("tasks", limit=101).status_code == 400
    assert read("tasks", operation="approve").status_code == 400
    first = read("tasks", limit=1).json()
    assert first["items"][0]["id"] == tasks[1]["id"]
    cursor = first["next_cursor"]
    assert read("tasks", cursor=cursor, project_id=other).status_code == 400
    assert read("tasks", cursor=cursor, query="alpha").status_code == 400
    assert read("tasks", cursor=cursor).json()["items"][0]["id"] == tasks[0]["id"]
    assert len(read("tasks", query="alpha").json()["items"]) == 1
    k = tasks[0]["id"]
    detail = read("task", task_id=k).json()
    assert detail["state"] == "proposed" and detail["policy"]["model"] == "model"
    assert token not in str(detail) and "provider_profile_ref" not in str(detail)
    assert read("task", task_id=k, project_id=other).status_code == 400
    assert read("events", task_id=k, after_seq=0).json()["items"][0]["kind"] == "created"
    assert read("events", task_id=k, after_seq=-1).status_code == 400
    assert read("events", task_id=k, project_id=other).status_code == 400
    assert not runtime.collaboration_worker.jobs
    assert (
        client.post(
            "/api/ui/collaboration",
            json=dict(operation="approve", project_id=p, task_id=k, expected_version=1),
        ).status_code
        == 403
    )
    assert local("reject", task_id=k, expected_version=1).status_code == 200
    assert read("tasks", view="history").json()["items"][0]["id"] == k
    assert read("tasks", view="board").json()["items"][0]["id"] != k
    store.projects.pause(p)
    assert read("tasks").status_code == 400
    assert read("task", task_id=k).status_code == 400
    client.cookies.clear()
    assert read("tasks").status_code == 401


def test_evidence_is_paged_and_scoped(service):  # noqa: F811
    from tests.storage.test_collaboration import approved, start
    from memory_hub.collaboration_models import LeadRef, TaskSpec, RunnerEvent

    client, _, p, _, runtime = service
    c = runtime.store.collaboration
    spec = TaskSpec("inspect", "ok", "fake", ("src/a.py",), (), LeadRef("codex"), 1, readonly=True)
    with runtime.store.transaction():
        t = approved(c, p, spec)
        a = start(c, p, t)
        k = t["id"]
        ref = c.append_event(p, k, RunnerEvent(a["id"], "event", 1, "assistant", "中文<script>正文"))[
            "evidence_id"
        ]

    def read(**args):
        return client.get(
            "/api/ui/collaboration-evidence",
            params=dict({"project_id": p, "task_id": k, "evidence_id": ref}, **args),
        )

    first = read(max_chars=2).json()
    assert first["text"] == "中文"
    assert read(cursor=first["next_cursor"]).json()["text"] == "<script>正文"
    assert read(task_id="another").status_code == 400
    assert read(path="../outside").status_code == 400
    assert read(max_chars=30001).status_code == 400
    assert read(cursor="bad").status_code == 400
    with runtime.store.transaction():
        runtime.store.db.execute("UPDATE collaboration_evidence SET cleared=1 WHERE id=?", (ref,))
    cleared = read(cursor=first["next_cursor"]).json()
    assert cleared["cleared"] and not cleared["text"] and cleared["next_cursor"] is None


def test_board_revision_origin_and_project_bound_sources(service, monkeypatch):  # noqa: F811
    from dataclasses import replace

    from memory_hub.collaboration_models import LeadRef, TaskSpec
    from tests.api.test_web import BASE

    client, _, p, local, runtime = service
    store = runtime.store
    other = store.create_project("another", [])
    store.add_message(other, "source", "codex", "m1", "user", "private", source="fixture", position=0)
    lead = LeadRef("codex", hub_session_id="codex:source")
    spec = TaskSpec("first", "ok", "fake", ("src/a.py",), (), lead, 1, readonly=True)
    task = store.collaboration.create_task(p, spec, "proposal")
    key = task["id"]
    params = dict(project_id=p, task_id=key)
    url = "/api/ui/collaboration-task"
    assert client.get(url, params=params).json()["sessions"][0]["session_id"] is None
    store.add_message(p, "source", "codex", "m2", "user", "public", source="fixture", position=1)
    store.collaboration.revise_task(p, key, replace(spec, goal="second"), task["state_version"])
    detail = client.get(url, params=params).json()
    assert detail["sessions"][0]["session_id"] == "codex:source"
    assert detail["spec"]["goal"] == "second"
    old = client.get(url, params=dict(params, revision=1)).json()
    assert old["spec"]["goal"] == "first"
    assert local("approve", task_id=key, expected_version=task["state_version"]).status_code == 400
    body = dict(params, operation="approve", expected_version=detail["state_version"])
    for origin in (BASE, "https://example.invalid"):
        headers = {"Origin": origin, "X-CSRF-Token": "invalid"}
        assert client.post("/api/ui/collaboration", headers=headers, json=body).status_code == 403
    assert store.collaboration.get_task(p, key)["state"] == "proposed"

    def fail(*args):
        raise ValueError("private-provider-secret")

    monkeypatch.setattr(runtime.collaboration_loop, "detail", fail)
    response = client.get(url, params=params)
    assert response.status_code == 400 and "private-provider-secret" not in response.text
