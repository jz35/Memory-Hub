"""P4 tests: round-robin fairness, targeted overflow rescans, silent-miss recovery, and event-driven wakeups."""

from __future__ import annotations

import asyncio
from contextlib import closing, suppress
import json
import os
import time

import pytest

import memory_hub.ingestion.collector as collector_mod
from memory_hub.ingestion.collector import Collector
from memory_hub.ingestion.targeted_scheduler import TargetedScheduler
from memory_hub.models import Source
from memory_hub.storage.store import HubStore


def _codex_meta(cwd: str, sid: str) -> str:
    return json.dumps({"type": "session_meta", "payload": {"id": sid, "cwd": cwd}}, ensure_ascii=False) + "\n"


def _codex_msg(role: str, native_id: str, text: str) -> str:
    ctype = "input_text" if role == "user" else "output_text"
    return (
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": role,
                    "id": native_id,
                    "content": [{"type": ctype, "text": text}],
                },
            },
            ensure_ascii=False,
        )
        + "\n"
    )


def test_round_robin_scheduler_prevents_single_source_starvation():
    sched = TargetedScheduler(max_queue_items=1000, max_concurrent_sources=4, history_quota_ratio=0.0)
    for i in range(500):
        assert sched.enqueue(f"/a/f{i}.jsonl", "src-a", "/a", priority="live", est_bytes=10)
    assert sched.enqueue("/b/only.jsonl", "src-b", "/b", priority="live", est_bytes=10)

    batch = sched.pop_batch(max_items=4)
    sources = [item.source_key for item in batch]
    assert "src-b" in sources, f"Source B was starved by Source A flood: {sources}"
    assert "src-a" in sources


def test_ten_source_burst_drains_in_single_sync_targeted_without_enumeration(tmp_path):
    alpha_repo = (tmp_path / "alpha").resolve()
    beta_repo = (tmp_path / "beta").resolve()
    alpha_repo.mkdir()
    beta_repo.mkdir()
    sources = []
    files = []

    class _CountingCollector(Collector):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.iter_calls = 0

        def _iter_logs(self, source, root, archive):
            self.iter_calls += 1
            yield from super()._iter_logs(source, root, archive)

    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pa = store.create_project("Alpha", [str(alpha_repo)])
        pb = store.create_project("Beta", [str(beta_repo)])
        for idx in range(10):
            sdir = (tmp_path / f"src_{idx}").resolve()
            sdir.mkdir()
            repo = alpha_repo if idx < 5 else beta_repo
            pid = pa if idx < 5 else pb
            f = sdir / f"s{idx}.jsonl"
            f.write_text(_codex_meta(str(repo), f"s{idx}") + _codex_msg("user", f"m{idx}-0", f"init{idx}"), encoding="utf-8")
            sources.append(Source("codex", str(sdir), pid))
            files.append((f, repo, idx))

        col = _CountingCollector(store, sources)
        col.scan_once()
        col.iter_calls = 0

        for f, _repo, idx in files:
            with f.open("ab") as fh:
                fh.write(_codex_msg("assistant", f"m{idx}-b", f"burstp4s{idx}").encode("utf-8"))
        assert col.enqueue_changed_paths([str(f) for f, _, _ in files]) == 10
        outcome = col.sync_targeted(max_files=64)
        assert outcome["processed"] == 10
        assert col.iter_calls == 0

        for idx in range(5):
            assert len(store.search_context(pa, f"burstp4s{idx}")["items"]) == 1
            assert store.search_context(pb, f"burstp4s{idx}")["items"] == []
        for idx in range(5, 10):
            assert len(store.search_context(pb, f"burstp4s{idx}")["items"]) == 1
            assert store.search_context(pa, f"burstp4s{idx}")["items"] == []


def test_overflow_rescans_only_affected_root(tmp_path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    src_a = (tmp_path / "src_a").resolve()
    src_b = (tmp_path / "src_b").resolve()
    src_a.mkdir()
    src_b.mkdir()
    fa = src_a / "a1.jsonl"
    fa2 = src_a / "a2.jsonl"
    fb = src_b / "b1.jsonl"
    fa.write_text(_codex_meta(str(repo), "sa1") + _codex_msg("user", "a1", "init_a1"), encoding="utf-8")
    fa2.write_text(_codex_meta(str(repo), "sa2") + _codex_msg("user", "a2", "init_a2"), encoding="utf-8")
    fb.write_text(_codex_meta(str(repo), "sb1") + _codex_msg("user", "b1", "init_b1"), encoding="utf-8")

    class _RootTracker(Collector):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.scanned_roots: list[str] = []

        def _iter_logs(self, source, root, archive):
            self.scanned_roots.append(str(root))
            yield from super()._iter_logs(source, root, archive)

    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pid = store.create_project("Proj", [str(repo)])
        tiny = TargetedScheduler(max_queue_items=1, max_queue_bytes=1024 * 1024)
        col = _RootTracker(store, [Source("codex", str(src_a), pid), Source("codex", str(src_b), pid)], scheduler=tiny)
        col.scan_once()
        col.scanned_roots.clear()

        with fa2.open("ab") as fh:
            fh.write(_codex_msg("user", "a2-new", "overflow_a2_marker").encode("utf-8"))
        # Overflow happens strictly on src_a; src_b must NOT be rescanned.
        col.enqueue_changed_paths([str(fa), str(fa2)])
        assert tiny.overflow_events >= 1
        outcome = col.sync_targeted()
        assert outcome["recovered"] is True
        assert col.scanned_roots == [str(src_a)], col.scanned_roots
        assert len(store.search_context(pid, "overflow_a2_marker")["items"]) == 1


@pytest.mark.asyncio
async def test_silent_missed_watcher_event_caught_by_verification_rescan(tmp_path, monkeypatch):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = (tmp_path / "logs").resolve()
    logs.mkdir()
    log = logs / "s1.jsonl"
    log.write_text(_codex_meta(str(repo), "s1") + _codex_msg("user", "m0", "initial_silent"), encoding="utf-8")

    async def _silent_awatch(*_paths, **_kwargs):
        if False:
            yield set()
        while True:
            await asyncio.sleep(5)

    monkeypatch.setattr(collector_mod, "awatch", _silent_awatch)

    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pid = store.create_project("SilentProj", [str(repo)])
        col = Collector(store, [Source("codex", str(logs), pid)], rescan_seconds=0.3, root_poll_seconds=5.0)
        task = asyncio.create_task(col.run())
        try:
            await asyncio.sleep(0.15)
            with log.open("ab") as fh:
                fh.write(_codex_msg("assistant", "m1", "missed_by_watcher_caught").encode("utf-8"))
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if store.search_context(pid, "missed_by_watcher_caught")["items"]:
                    break
                await asyncio.sleep(0.05)
            assert len(store.search_context(pid, "missed_by_watcher_caught")["items"]) == 1
        finally:
            col.stop.set()
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=4.0)


@pytest.mark.asyncio
async def test_event_driven_wakeup_ingests_under_250ms(tmp_path, monkeypatch):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = (tmp_path / "logs").resolve()
    logs.mkdir()
    log = logs / "s1.jsonl"
    log.write_text(_codex_meta(str(repo), "s1") + _codex_msg("user", "m0", "init_wake"), encoding="utf-8")

    async def _idle_awatch(*_paths, **_kwargs):
        if False:
            yield set()
        while True:
            await asyncio.sleep(5)

    monkeypatch.setattr(collector_mod, "awatch", _idle_awatch)

    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pid = store.create_project("WakeProj", [str(repo)])
        col = Collector(store, [Source("codex", str(logs), pid)], rescan_seconds=300.0, root_poll_seconds=60.0)
        task = asyncio.create_task(col.run())
        try:
            await asyncio.sleep(0.15)
            with log.open("ab") as fh:
                fh.write(_codex_msg("assistant", "m1", "fast_wake_marker").encode("utf-8"))
            t0 = time.perf_counter()
            col.enqueue_changed_paths([str(log)])
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if store.search_context(pid, "fast_wake_marker")["items"]:
                    break
                await asyncio.sleep(0.01)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert len(store.search_context(pid, "fast_wake_marker")["items"]) == 1
            assert elapsed_ms < 250.0, f"Event-driven wakeup too slow: {elapsed_ms:.1f} ms"
        finally:
            col.stop.set()
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=4.0)


def test_warm_rescan_executes_zero_per_file_sqlite_queries(tmp_path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = (tmp_path / "logs").resolve()
    logs.mkdir()
    past = time.time() - 2.0
    for i in range(20):
        file_path = logs / f"f{i}.jsonl"
        file_path.write_text(
            _codex_meta(str(repo), f"s{i}") + _codex_msg("user", f"m{i}", f"warmq_{i}"), encoding="utf-8"
        )
        os.utime(file_path, (past, past))

    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pid = store.create_project("WarmProj", [str(repo)])
        col = Collector(store, [Source("codex", str(logs), pid)])
        col.scan_once()

        real_db = store.db
        queries: list[str] = []

        class _SpyDB:
            def execute(self, sql, *args):
                queries.append(sql)
                return real_db.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(real_db, name)

        store.db = _SpyDB()
        col.scan_once()
        store.db = real_db
        # Only 3 bulk prefetch queries + 2 per-source root diagnostic clears (0 per-file queries across 20 files).
        assert len(queries) == 5, f"Expected 3 bulk + 2 per-source queries (0 per-file), got {len(queries)}: {queries}"
        assert queries[:3] == [
            "SELECT source_id, state FROM checkpoints",
            "SELECT source_id FROM diagnostics WHERE detail=?",
            "SELECT id FROM projects WHERE enabled=1",
        ]


def test_same_size_same_mtime_rewrite_within_racy_window_quarantines(tmp_path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    racy_log = (tmp_path / "racy.jsonl").resolve()
    settled_log = (tmp_path / "settled.jsonl").resolve()

    def _line(text: str) -> bytes:
        return _codex_msg("user", "", text).encode("utf-8")

    racy_log.write_bytes(_line("不要复活这条记录"))
    settled_log.write_text(
        _codex_meta(str(repo), "settled") + _codex_msg("user", "sm1", "settled_msg"), encoding="utf-8"
    )

    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pid = store.create_project("RacyProj", [str(repo)])
        racy_src = Source("codex", str(racy_log), pid)
        settled_src = Source("codex", str(settled_log), pid)
        col = Collector(store, [racy_src, settled_src])
        col.scan_once()

        racy_key = Collector.key(racy_src, racy_log)
        settled_key = Collector.key(settled_src, settled_log)
        mid = store.search_context(pid, "记录")["items"][0]["id"]
        store.delete_messages(pid, [mid])

        # Rewrite and scan immediately so mtime falls inside the racily-clean window.
        racy_log.write_bytes(_line("不要复活这条记录") + _line("新记录"))
        col.scan_once()
        cp = store.checkpoint(racy_key)
        assert cp.get("mtime_racy") is True
        orig_mtime = racy_log.stat().st_mtime_ns

        # Same-size rewrite pinned to the exact same mtime_ns reproduces Windows NTFS same-tick writes.
        second = _line("新记录") + _line("不要复活这条记录")
        assert len(second) == racy_log.stat().st_size
        racy_log.write_bytes(second)
        os.utime(racy_log, ns=(orig_mtime, orig_mtime))
        col.scan_once()

        assert "quarantined" in [r["status"] for r in store.status()["sources"]]
        assert store.search_context(pid, "复活")["items"] == []

        # Verify a non-rewritten file clears mtime_racy once its mtime ages past the window.
        now_ns = time.time_ns()
        os.utime(settled_log, ns=(now_ns, now_ns))
        col.scan_once()
        assert store.checkpoint(settled_key).get("mtime_racy") is True
        past = time.time() - 2.0
        os.utime(settled_log, (past, past))
        col.scan_once()
        assert "mtime_racy" not in store.checkpoint(settled_key)

