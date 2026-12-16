import json

from starlette.testclient import TestClient

from memory_hub.config import HubConfig
from memory_hub.api.app import create_app
from memory_hub.storage.store import HubStore


def test_http_auth_origin_and_separate_admin_capability(tmp_path):
    config = HubConfig.initialize(tmp_path / "hub")
    app = create_app(config)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.get("/health").json()["status"] == "running"
        assert client.get("/admin/status").status_code == 401
        assert (
            client.get("/admin/status", headers={"Authorization": "Bearer " + config.read_token}).status_code
            == 403
        )
        headers = {"Authorization": "Bearer " + config.admin_token}
        assert client.get("/admin/status", headers=headers).status_code == 200
        assert (
            client.get("/admin/status", headers={**headers, "Origin": "https://evil.example"}).status_code
            == 403
        )
        assert client.get("/health", headers={"Host": "evil.example"}).status_code == 403


def test_management_can_register_collect_search_export_and_delete(tmp_path):
    config = HubConfig.initialize(tmp_path / "hub")
    path = tmp_path / "cursor.jsonl"
    path.write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": "验证码5分钟"}}) + "\n"
    )
    with TestClient(create_app(config), base_url="http://127.0.0.1:8765") as client:
        client.headers["Authorization"] = "Bearer " + config.admin_token
        project = client.post(
            "/admin/action", json={"action": "project_add", "name": "demo", "paths": []}
        ).json()
        assert "error" not in project
        pid = project["id"]
        response = client.post(
            "/admin/action",
            json={"action": "source_add", "tool": "cursor", "path": str(path), "project_id": pid},
        )
        assert response.status_code == 200
        assert client.post("/admin/action", json={"action": "scan"}).status_code == 200
        export = client.post("/admin/action", json={"action": "export", "project_id": pid}).json()
        assert export["messages"][0]["text"] == "验证码5分钟"
        mid = export["messages"][0]["id"]
        assert (
            client.post(
                "/admin/action", json={"action": "delete", "project_id": pid, "message_ids": [mid]}
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/admin/action",
                json={"action": "delete", "project_id": pid, "message_ids": [mid], "confirm": True},
            ).status_code
            == 200
        )
        assert (
            client.post("/admin/action", json={"action": "export", "project_id": pid}).json()["messages"]
            == []
        )


def test_config_tokens_persist_and_never_appear_in_status(tmp_path):
    first = HubConfig.initialize(tmp_path)
    second = HubConfig.load(tmp_path)
    assert first.read_token == second.read_token
    assert first.admin_token != first.read_token
    assert first.read_token not in json.dumps(first.public())
    assert first.admin_token not in json.dumps(first.public())


def test_invalid_management_request_is_actionable_not_server_crash(tmp_path):
    config = HubConfig.initialize(tmp_path / "hub")
    with TestClient(create_app(config), base_url="http://127.0.0.1:8765") as client:
        client.headers["Authorization"] = "Bearer " + config.admin_token
        result = client.post("/admin/action", json={"action": "project_add"})
        assert result.status_code == 400 and "error" in result.json()


def test_one_service_per_data_directory(tmp_path):
    config = HubConfig.initialize(tmp_path)
    with TestClient(create_app(config), base_url="http://127.0.0.1:8765"):
        try:
            with TestClient(create_app(config), base_url="http://127.0.0.1:8765"):
                raise AssertionError("second service should not acquire data directory")
        except RuntimeError as exc:
            assert "already running" in str(exc)


def test_paused_project_hidden_even_from_id_reads(tmp_path):
    config = HubConfig.initialize(tmp_path / "hub")
    store = HubStore(config.db_path)
    pid = store.create_project("A", [])
    store.add_message(pid, "s", "codex", "m", "user", "hello", source="fixture", position=0)
    store.pause(pid)
    store.close()
    with TestClient(create_app(config), base_url="http://127.0.0.1:8765") as client:
        client.headers["Authorization"] = "Bearer " + config.admin_token
        assert client.post("/admin/action", json={"action": "export", "project_id": pid}).status_code == 400
