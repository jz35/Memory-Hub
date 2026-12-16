import os
from pathlib import Path
import subprocess
import sys
import json


def run(*args):
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
        "PYTHONIOENCODING": "utf-8",
    }
    return subprocess.run(
        [sys.executable, "-m", "memory_hub", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )


def test_init_and_generated_configuration_do_not_change_global_clients(tmp_path):
    result = run("--data-dir", str(tmp_path / "data"), "init")
    assert result.returncode == 0, result.stderr
    info = json.loads(result.stdout)
    assert "read_token" not in info and "admin_token" not in info
    settings = run("--data-dir", str(tmp_path / "data"), "client-config")
    assert settings.returncode == 0, settings.stderr
    payload = json.loads(settings.stdout)
    assert payload["cursor"]["mcpServers"]["memory-hub"]["url"].endswith("/mcp")
    assert payload["codex"]["url"].endswith("/mcp")


def test_offline_restore_rejects_missing_backup(tmp_path):
    result = run("--data-dir", str(tmp_path / "data"), "restore", "--backup", str(tmp_path / "missing.db"))
    assert result.returncode != 0
    assert "error" in result.stdout.lower() or "error" in result.stderr.lower()


def test_offline_restore_recovers_deleted_message_and_respects_service_lock(tmp_path):
    from memory_hub.cli import main
    from memory_hub.config import HubConfig, InstanceLock
    from memory_hub.storage.store import HubStore

    config = HubConfig.initialize(tmp_path / "data")
    store = HubStore(config.db_path)
    pid = store.create_project("backup", [])
    mid = store.add_message(pid, "s", "codex", "m", "user", "恢复验证码", source="fixture", position=0)
    target = tmp_path / "backup.sqlite3"
    store.backup(target)
    store.delete_messages(pid, [mid])
    store.close()
    argv = ["--data-dir", str(config.data_dir), "restore", "--backup", str(target)]
    with InstanceLock(config.data_dir):
        assert main(argv) == 1
    assert main(argv) == 0
    store = HubStore(config.db_path)
    assert store.search_context(pid, "验证码")["items"][0]["id"] == mid
    store.close()
