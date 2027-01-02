"""P6 rollback drills and fast shift-left performance regression guards."""

from __future__ import annotations

from contextlib import closing
import json
import time

from memory_hub.config import HubConfig
from memory_hub.ingestion.collector import Collector
from memory_hub.models import Source
from memory_hub.modules.handoff.public import build_structured_handoff_use_case
from memory_hub.storage import migrations
from memory_hub.storage.store import HubStore


def _codex_meta(cwd: str, sid: str) -> str:
    return (
        json.dumps(
            {
                "type": "session_meta",
                "timestamp": "2026-12-27T00:00:00Z",
                "payload": {"id": sid, "cwd": cwd},
            },
            ensure_ascii=False,
        )
        + "\n"
    )


def _codex_line(cwd: str, sid: str, idx: int, text: str) -> str:
    role = "user" if idx % 2 == 0 else "assistant"
    ctype = "input_text" if role == "user" else "output_text"
    return (
        json.dumps(
            {
                "type": "response_item",
                "timestamp": f"2026-12-27T00:{idx // 60:02d}:{idx % 60:02d}Z",
                "payload": {
                    "type": "message",
                    "id": f"m-{sid}-{idx}",
                    "role": role,
                    "content": [{"type": ctype, "text": text}],
                },
            },
            ensure_ascii=False,
        )
        + "\n"
    )


def test_rollback_drills_for_scheduler_handoff_and_v22_db(tmp_path, monkeypatch):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()
    log_file = logs / "s1.jsonl"
    log_file.write_text(
        _codex_meta(str(repo), "s1") + _codex_line(str(repo), "s1", 0, "rollbackunique baseline"),
        encoding="utf-8",
    )

    # 1. Retired transition flags are ignored on load and omitted when re-saved.
    cfg = HubConfig.initialize(tmp_path / "cfg")
    cfg_path = cfg.data_dir / "config.json"
    raw_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    raw_cfg["targeted_scheduling"] = False
    raw_cfg["use_adapter_registry"] = False
    raw_cfg["structured_handoff_enabled"] = False
    cfg_path.write_text(json.dumps(raw_cfg), encoding="utf-8")
    loaded = HubConfig.load(cfg.data_dir)
    assert loaded.deprecated_settings == {
        "structured_handoff_enabled": False,
        "targeted_scheduling": False,
        "use_adapter_registry": False,
    }
    loaded.save()
    saved_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "targeted_scheduling" not in saved_cfg
    assert "use_adapter_registry" not in saved_cfg
    assert "structured_handoff_enabled" not in saved_cfg

    with closing(HubStore(tmp_path / "legacy.sqlite3")) as store:
        pid = store.create_project("Alpha", [str(repo)])
        col = Collector(store, [Source("codex", str(logs))])
        col.scan_once()
        assert store.search_context(pid, "rollbackunique")["items"]

        # 2. create_handoff and read path always serve structured v1 cleanly (legacy rows synthesize).
        hid = store.create_handoff(pid, "Legacy H", "Legacy summary", ["step"], ["a.py"], "claude")["id"]
        default_res = build_structured_handoff_use_case(store).execute(hid, pid)
        assert default_res["format"] == "structured_v1"
        assert store.get_handoff(hid, project_id=pid)["summary"] == "Legacy summary"

    # 3. Schema v22 -> v23 upgrade creates backup and preserves existing data.
    v22_path = tmp_path / "v22.sqlite3"
    with monkeypatch.context() as m:
        m.setattr(migrations, "SCHEMA_VERSION", 22)
        with closing(HubStore(v22_path)) as old:
            old_pid = old.create_project("OldProj", [str(repo)])
            old_hid = old.create_handoff(old_pid, "Keep", "Old body", [], [], "codex")["id"]
            assert old.db.execute("PRAGMA user_version").fetchone()[0] == 22

    with closing(HubStore(v22_path)) as upgraded:
        assert upgraded.db.execute("PRAGMA user_version").fetchone()[0] == migrations.SCHEMA_VERSION
        assert upgraded.get_handoff(old_hid, project_id=old_pid)["summary"] == "Old body"
    assert list(tmp_path.glob("pre-v23-*.sqlite3"))


def test_fast_perf_regression_guard_1000_msgs_and_zero_scan_append(tmp_path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()
    for fidx in range(10):
        content = _codex_meta(str(repo), f"s{fidx}") + "".join(
            _codex_line(str(repo), f"s{fidx}", i, f"perfguard msg {fidx}_{i} 性能优化测试")
            for i in range(100)
        )
        (logs / f"s{fidx}.jsonl").write_text(content, encoding="utf-8")

    class _Observed(Collector):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.iter_calls = 0

        def _iter_logs(self, source, root, archive):
            self.iter_calls += 1
            yield from super()._iter_logs(source, root, archive)

    with closing(HubStore(tmp_path / "perf.sqlite3")) as store:
        pid = store.create_project("Perf", [str(repo)])
        col = _Observed(store, [Source("codex", str(logs))])
        t0 = time.perf_counter()
        col.scan_once()
        cold_s = time.perf_counter() - t0
        count = store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid,)).fetchone()[0]
        assert count == 1000
        # Generous cross-OS CI floor (1000 msgs in <5s, catches catastrophic regressions without flaking).
        assert cold_s < 5.0, f"1000-msg cold import regressed: {cold_s:.3f}s"

        target = logs / "s0.jsonl"
        marker = "perfshiftleft999"
        with target.open("ab") as fh:
            fh.write(_codex_line(str(repo), "s0", 100, marker).encode("utf-8"))
        col.iter_calls = 0
        col.enqueue_changed_paths([str(target)])
        col.sync_targeted()
        assert col.iter_calls == 0
        assert len(store.search_context(pid, marker)["items"]) == 1
