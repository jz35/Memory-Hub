"""End-to-end tests for P3 targeted incremental collection and rollback switch."""

from contextlib import closing
import json

import zstandard as zstd

from memory_hub.config import HubConfig
from memory_hub.ingestion.collector import Collector
from memory_hub.ingestion.targeted_scheduler import TargetedScheduler
from memory_hub.models import Source
from memory_hub.storage.store import HubStore


class _CountingCollector(Collector):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.iter_logs_calls = 0

    def _iter_logs(self, source, root, archive):
        self.iter_logs_calls += 1
        yield from super()._iter_logs(source, root, archive)


def _codex_line(kind: str, payload: dict) -> str:
    return json.dumps({"type": kind, "payload": payload}, ensure_ascii=False) + "\n"


def test_single_file_append_avoids_directory_enumeration(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    src = tmp_path / "codex"
    src.mkdir()
    for i in range(10):
        f = src / f"s-{i}.jsonl"
        f.write_text(
            _codex_line("session_meta", {"id": f"s-{i}", "cwd": str(proj)})
            + _codex_line(
                "response_item",
                {
                    "type": "message",
                    "role": "user",
                    "id": f"m-{i}-0",
                    "content": [{"type": "input_text", "text": f"init-{i}"}],
                },
            ),
            encoding="utf-8",
        )

    with closing(HubStore(tmp_path / "hub.sqlite3")) as hub:
        pid = hub.create_project("p", [str(proj)])
        collector = _CountingCollector(hub, [Source("codex", str(src))])
        collector.scan_once()
        assert collector.iter_logs_calls == 1

        # Reset counter and perform targeted single-file append
        collector.iter_logs_calls = 0
        target = src / "s-3.jsonl"
        with target.open("a", encoding="utf-8") as fh:
            fh.write(
                _codex_line(
                    "response_item",
                    {
                        "type": "message",
                        "role": "assistant",
                        "id": "m-3-live",
                        "content": [{"type": "output_text", "text": "targeted_live_marker"}],
                    },
                )
            )
        count = collector.enqueue_changed_paths([str(target)])
        assert count == 1
        outcome = collector.sync_targeted()
        assert outcome["processed"] == 1
        assert outcome["recovered"] is False
        assert collector.iter_logs_calls == 0

        hits = hub.search_context(pid, "targeted_live_marker")
        assert any("targeted_live_marker" in h["text"] for h in hits["items"])


def test_overflow_recovery_and_compressed_archive_zero_loss(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    src = tmp_path / "codex"
    src.mkdir()
    z_raw = (
        _codex_line("session_meta", {"id": "z-1", "cwd": str(proj)})
        + _codex_line(
            "response_item",
            {
                "type": "message",
                "role": "user",
                "id": "zm-1",
                "content": [{"type": "input_text", "text": "archive_marker_1"}],
            },
        )
    ).encode("utf-8")
    (src / "arch.jsonl.zst").write_bytes(zstd.ZstdCompressor().compress(z_raw))
    plain = src / "plain.jsonl"
    plain.write_text(
        _codex_line("session_meta", {"id": "p-1", "cwd": str(proj)})
        + _codex_line(
            "response_item",
            {
                "type": "message",
                "role": "user",
                "id": "pm-1",
                "content": [{"type": "input_text", "text": "plain_marker_1"}],
            },
        ),
        encoding="utf-8",
    )

    with closing(HubStore(tmp_path / "hub.sqlite3")) as hub:
        pid = hub.create_project("p", [str(proj)])
        # Tiny scheduler forces overflow recovery on second file
        tiny = TargetedScheduler(max_queue_items=1, max_queue_bytes=1024 * 1024)
        collector = _CountingCollector(hub, [Source("codex", str(src))], scheduler=tiny)
        collector.enqueue_changed_paths([str(plain), str(src / "arch.jsonl.zst")])
        assert tiny.overflow_events >= 1
        outcome = collector.sync_targeted()
        assert outcome["recovered"] is True
        assert collector.iter_logs_calls == 1
        total = hub.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid,)).fetchone()[0]
        assert total == 2


def test_retired_targeted_scheduling_flag_migrates_cleanly(tmp_path):
    cfg = HubConfig.initialize(tmp_path / "data")
    cfg_path = cfg.data_dir / "config.json"
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    raw["targeted_scheduling"] = False
    cfg_path.write_text(json.dumps(raw), encoding="utf-8")
    reloaded = HubConfig.load(tmp_path / "data")
    assert reloaded.deprecated_settings == {"targeted_scheduling": False}
    reloaded.save()
    assert "targeted_scheduling" not in json.loads(cfg_path.read_text(encoding="utf-8"))
