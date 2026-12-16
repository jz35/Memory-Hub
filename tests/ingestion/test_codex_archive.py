import json

import zstandard

from memory_hub.ingestion.autoproject import _session_cwd
from memory_hub.ingestion.collector import Collector
from memory_hub.ingestion.discovery import DiscoveryManager
from memory_hub.models import Source
from memory_hub.storage.store import HubStore


def codex_bytes(cwd, text, sid="session"):
    records = [
        {"type": "session_meta", "payload": {"id": sid, "cwd": str(cwd)}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": text}},
    ]
    return "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records).encode()


def archive_path(path):
    return path.with_name(path.name + ".zst")


def write_archive(path, payload):
    path.write_bytes(zstandard.ZstdCompressor(level=3).compress(payload))


def texts(store, project):
    return [row["text"] for row in store.export(project)["messages"]]


def test_compressed_codex_log_resumes_the_plain_file_without_duplicating(tmp_path):
    store = HubStore(tmp_path / "hub.sqlite3")
    workspace = tmp_path / "workspace"
    project = store.create_project("Archive", [str(workspace)])
    root = tmp_path / "sessions"
    root.mkdir()
    path = root / "session.jsonl"
    original = codex_bytes(workspace, "已采集的原文")
    path.write_bytes(original)
    discovery = DiscoveryManager(store)
    discovery.register(project, "codex", str(root), include_history=True)
    collector = Collector(store, [], discovery=discovery)
    collector.scan_once()
    assert texts(store, project) == ["已采集的原文"]
    kept = store.export(project)["messages"][0]["id"]
    assert store.export(project)["messages"][0]["source"].endswith("session.jsonl")

    path.unlink()
    collector.scan_once()
    assert any(row.get("code") == "file_missing" for row in store.status()["sources"])

    write_archive(archive_path(path), original)
    collector.scan_once()
    collector.scan_once()
    assert texts(store, project) == ["已采集的原文"]
    assert store.export(project)["messages"][0]["id"] == kept
    assert all(row.get("code") != "file_missing" for row in store.status()["sources"])
    checkpoint = store.checkpoint(Collector.key(Source("codex", str(path.resolve()), project), path))
    assert checkpoint["storage"] == "zstd" and checkpoint["archive_complete"] is True

    message = original + json.dumps(
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "压缩后新增"}},
        ensure_ascii=False,
    ).encode() + b"\n"
    write_archive(archive_path(path), message)
    collector.scan_once()
    assert texts(store, project) == ["已采集的原文", "压缩后新增"]
    assert store.export(project)["messages"][0]["id"] == kept
    store.close()


def test_archive_only_history_is_ingested_under_the_plain_name(tmp_path):
    store = HubStore(tmp_path / "hub.sqlite3")
    workspace = tmp_path / "workspace"
    project = store.create_project("Archive", [str(workspace)])
    root = tmp_path / "sessions"
    root.mkdir()
    logical = root / "only-archive.jsonl"
    write_archive(archive_path(logical), codex_bytes(workspace, "只存在于压缩文件"))
    assert _session_cwd(logical) == str(workspace)
    discovery = DiscoveryManager(store)
    discovery.register(project, "codex", str(root), include_history=True)
    Collector(store, [], discovery=discovery).scan_once()
    exported = store.export(project)["messages"]
    assert [row["text"] for row in exported] == ["只存在于压缩文件"]
    assert exported[0]["source"] == str(logical.resolve())
    listed = DiscoveryManager.files(root, "codex")
    assert list(listed) == [logical]
    assert list(DiscoveryManager.files(root, "cursor")) == []
    store.close()


def test_plain_log_stays_authoritative_when_an_archive_is_also_present(tmp_path):
    store = HubStore(tmp_path / "hub.sqlite3")
    workspace = tmp_path / "workspace"
    project = store.create_project("Archive", [str(workspace)])
    root = tmp_path / "sessions"
    root.mkdir()
    path = root / "both.jsonl"
    path.write_bytes(codex_bytes(workspace, "明文仍在"))
    write_archive(archive_path(path), codex_bytes(workspace, "压缩副本不应被读"))
    discovery = DiscoveryManager(store)
    discovery.register(project, "codex", str(root), include_history=True)
    Collector(store, [], discovery=discovery).scan_once()
    assert texts(store, project) == ["明文仍在"]
    store.close()


def test_replaced_archive_after_deletion_stays_quarantined(tmp_path):
    store = HubStore(tmp_path / "hub.sqlite3")
    workspace = tmp_path / "workspace"
    project = store.create_project("Archive", [str(workspace)])
    path = tmp_path / "session.jsonl"
    original = codex_bytes(workspace, "不要复活这条记录")
    path.write_bytes(original)
    collector = Collector(store, [Source("codex", str(path), project)])
    collector.scan_once()
    message = store.search_context(project, "复活")["items"][0]["id"]
    store.delete_messages(project, [message])
    path.unlink()
    write_archive(archive_path(path), original)
    collector.scan_once()
    assert store.search_context(project, "复活")["items"] == []
    assert "quarantined" not in [row["status"] for row in store.status()["sources"]]
    write_archive(archive_path(path), codex_bytes(workspace, "另一份内容"))
    collector.scan_once()
    assert "quarantined" in [row["status"] for row in store.status()["sources"]]
    assert store.search_context(project, "复活")["items"] == []
    assert store.search_context(project, "另一份")["items"] == []
    store.close()


def test_unreadable_archive_does_not_stop_the_scan(tmp_path):
    store = HubStore(tmp_path / "hub.sqlite3")
    workspace = tmp_path / "workspace"
    project = store.create_project("Archive", [str(workspace)])
    root = tmp_path / "sessions"
    root.mkdir()
    archive_path(root / "broken.jsonl").write_bytes(b"not zstd")
    discovery = DiscoveryManager(store)
    discovery.register(project, "codex", str(root), include_history=True)
    Collector(store, [], discovery=discovery).scan_once()
    assert store.status()["messages"] == 0
    assert discovery.status()[0]["counts"].get("accepted", 0) == 0
    store.close()
