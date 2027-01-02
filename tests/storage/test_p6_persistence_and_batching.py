"""P6 tests: deferred FTS5 flush, savepoint isolation, mid-batch resume, and concurrent R/W."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
import threading
import time

import pytest

from memory_hub.ingestion.collector import Collector
from memory_hub.models import Source
from memory_hub.storage.database import (
    BULK_CACHE_SIZE_KIB,
    BULK_WAL_AUTOCHECKPOINT,
    DEFAULT_BUSY_TIMEOUT_MS,
    DEFAULT_CACHE_SIZE_KIB,
    DEFAULT_WAL_AUTOCHECKPOINT,
)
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


def test_deferred_fts_eliminates_per_row_segment_flushes(tmp_path):
    with closing(HubStore(tmp_path / "fts_flush.sqlite3")) as store:
        pid = store.create_project("FlushProj", [])
        trace: list[str] = []
        store.db.set_trace_callback(trace.append)
        try:
            with store.transaction():
                for i in range(100):
                    store.add_message(
                        pid, "s1", "codex", f"k{i}", "user", f"flushtok_{i} common payload alpha beta",
                        source="fix", position=i,
                    )
        finally:
            store.db.set_trace_callback(None)

        idx_deletes = sum(1 for sql in trace if "DELETE FROM 'main'.'message_fts_idx'" in sql)
        data_replaces = sum(1 for sql in trace if "REPLACE INTO 'main'.'message_fts_data'" in sql)
        assert idx_deletes == 0, f"Unexpected FTS5 segment cascade deletes: {idx_deletes}"
        assert data_replaces <= 10, f"Unexpected FTS5 data block flushes: {data_replaces}"
        assert store.db.execute("SELECT count(*) FROM messages").fetchone()[0] == 100
        assert store.search_context(pid, "flushtok_77")["items"]


def test_in_transaction_search_sees_uncommitted_writes_and_rollback_clears_pending_fts(tmp_path):
    with closing(HubStore(tmp_path / "ryow.sqlite3")) as store:
        pid = store.create_project("RyowProj", [])
        with pytest.raises(RuntimeError, match="abort_tx"):
            with store.transaction():
                store.add_message(
                    pid, "s1", "codex", "m1", "user", "uncommitted_marker_p6 alpha",
                    source="fix", position=0,
                )
                assert store.database._pending_fts
                hits = store.search_context(pid, "uncommitted_marker_p6")["items"]
                assert len(hits) == 1
                raise RuntimeError("abort_tx")

        assert store.database._pending_fts == []
        for table in ("messages", "message_fts", "message_chunks", "fts_meta"):
            assert store.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_same_transaction_revision_and_delete_keep_fts_and_meta_consistent(tmp_path):
    with closing(HubStore(tmp_path / "revdel.sqlite3")) as store:
        pid = store.create_project("RevDelProj", [])
        with store.transaction():
            m1 = store.add_message(pid, "s1", "codex", "m1", "user", "obsoletep6old", source="fix", position=0)
            m2 = store.add_message(pid, "s1", "codex", "m2", "user", "deletedp6gone", source="fix", position=1)
            store.add_message(pid, "s1", "codex", "m1", "user", "revisedp6new", source="fix", position=0)
            store.delete_messages(pid, [m2])

        assert not store.search_context(pid, "obsoletep6old")["items"]
        assert not store.search_context(pid, "deletedp6gone")["items"]
        hits = store.search_context(pid, "revisedp6new")["items"]
        assert [h["id"] for h in hits] == [m1]
        for table in ("messages", "message_fts", "message_chunks", "fts_meta"):
            assert store.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 1


def test_batched_scan_savepoint_isolates_single_file_checkpoint_failure(tmp_path, monkeypatch):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = (tmp_path / "logs").resolve()
    logs.mkdir()
    files = []
    for i in range(10):
        fp = logs / f"f{i:02d}.jsonl"
        body = _codex_meta(str(repo), f"s{i}") + "".join(
            _codex_msg("user", f"m{i}_{j}", f"sp_file_{i}_msg_{j}") for j in range(5)
        )
        fp.write_text(body, encoding="utf-8")
        files.append(fp)

    with closing(HubStore(tmp_path / "sp.sqlite3")) as store:
        pid = store.create_project("SpProj", [str(repo)])
        src = Source("codex", str(logs), pid)
        col = Collector(store, [src])
        fail_key = Collector.key(src, files[4])
        real_save_cp = store.save_checkpoint

        def _fail_one(key, state):
            if key == fail_key:
                raise OSError("injected checkpoint write failure")
            return real_save_cp(key, state)

        monkeypatch.setattr(store, "save_checkpoint", _fail_one)
        col.scan_once()

        assert store.db.execute("SELECT count(*) FROM messages").fetchone()[0] == 45
        assert store.checkpoint(fail_key) == {}
        diag = store.db.execute("SELECT status FROM diagnostics WHERE source_id=?", (fail_key,)).fetchone()
        assert diag is not None and diag["status"] == "error"
        for idx, fp in enumerate(files):
            if idx != 4:
                assert store.checkpoint(Collector.key(src, fp))

        monkeypatch.setattr(store, "save_checkpoint", real_save_cp)
        col.scan_once()
        assert store.db.execute("SELECT count(*) FROM messages").fetchone()[0] == 50
        assert store.search_context(pid, "sp_file_4_msg_3")["items"]

        # Third scan is fully idempotent.
        col.scan_once()
        assert store.db.execute("SELECT count(*) FROM messages").fetchone()[0] == 50


def test_batched_scan_stop_mid_import_resumes_idempotently_after_reopen(tmp_path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = (tmp_path / "logs").resolve()
    logs.mkdir()
    for i in range(60):
        fp = logs / f"f{i:03d}.jsonl"
        body = _codex_meta(str(repo), f"s{i}") + "".join(
            _codex_msg("user", f"m{i}_{j}", f"resume_file_{i}_msg_{j}") for j in range(4)
        )
        fp.write_text(body, encoding="utf-8")

    db_path = tmp_path / "resume.sqlite3"
    with closing(HubStore(db_path)) as store:
        pid = store.create_project("ResumeProj", [str(repo)])
        col = Collector(store, [Source("codex", str(logs), pid)])
        real_commit = col._commit_prepared
        committed = 0

        def _stop_after_30(prepared, *, cp_cache=None):
            nonlocal committed
            res = real_commit(prepared, cp_cache=cp_cache)
            committed += 1
            if committed == 30:
                col.stop.set()
            return res

        col._commit_prepared = _stop_after_30
        col.scan_once()
        partial_count = store.db.execute("SELECT count(*) FROM messages").fetchone()[0]
        assert partial_count == 120

    # Reopen a fresh store + collector and resume cleanly to all 240 messages.
    with closing(HubStore(db_path)) as reopened:
        col2 = Collector(reopened, [Source("codex", str(logs), pid)])
        col2.scan_once()
        assert reopened.db.execute("SELECT count(*) FROM messages").fetchone()[0] == 240
        assert reopened.db.execute("SELECT count(*) FROM message_fts").fetchone()[0] == 240
        assert reopened.db.execute("SELECT count(*) FROM fts_meta").fetchone()[0] == 240
        for i in (0, 29, 30, 59):
            assert reopened.search_context(pid, f"resume_file_{i}_msg_0")["items"]


def test_concurrent_reader_during_batched_cold_import_no_lock_errors(tmp_path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = (tmp_path / "logs").resolve()
    logs.mkdir()
    for i in range(40):
        fp = logs / f"f{i:02d}.jsonl"
        body = _codex_meta(str(repo), f"s{i}") + "".join(
            _codex_msg("user", f"m{i}_{j}", f"concurrent_p6_{i}_{j} sharedterm") for j in range(20)
        )
        fp.write_text(body, encoding="utf-8")

    db_path = tmp_path / "conc.sqlite3"
    with closing(HubStore(db_path)) as writer:
        pid = writer.create_project("ConcProj", [str(repo)])
        col = Collector(writer, [Source("codex", str(logs), pid)])
        done = threading.Event()
        errors: list[BaseException] = []
        reads = 0

        def _reader():
            nonlocal reads
            try:
                with closing(HubStore(db_path)) as reader:
                    while not done.is_set():
                        reader.search_context(pid, "sharedterm", limit=10)
                        reads += 1
            except BaseException as exc:
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(_reader)
            try:
                while col.scan_once():
                    pass
            finally:
                done.set()
            fut.result(timeout=15)

        assert not errors, f"Reader errors during batched cold import: {errors}"
        assert reads >= 1
        assert writer.db.execute("SELECT count(*) FROM messages").fetchone()[0] == 800


def test_bulk_scan_mode_activates_and_restores_pragmas_on_completion_and_stop(tmp_path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = (tmp_path / "logs").resolve()
    logs.mkdir()
    for i in range(35):
        fp = logs / f"b{i:02d}.jsonl"
        body = _codex_meta(str(repo), f"bs{i}") + "".join(
            _codex_msg("user", f"bm{i}_{j}", f"bulk_mode_p6_{i}_{j}") for j in range(2)
        )
        fp.write_text(body, encoding="utf-8")

    with closing(HubStore(tmp_path / "bulk.sqlite3")) as store:
        pid = store.create_project("BulkProj", [str(repo)])
        col = Collector(store, [Source("codex", str(logs), pid)])
        transitions: list[tuple[bool, int, int]] = []
        flush_pragmas: list[tuple[int, int]] = []
        real_set_bulk = store.database.set_bulk_import_mode
        real_flush = col._flush_prepared_batch

        def _track_bulk(enabled: bool) -> None:
            real_set_bulk(enabled)
            csz = store.db.execute("PRAGMA cache_size").fetchone()[0]
            wac = store.db.execute("PRAGMA wal_autocheckpoint").fetchone()[0]
            transitions.append((enabled, csz, wac))

        def _track_flush(prepared_batch, *, cp_cache=None):
            csz = store.db.execute("PRAGMA cache_size").fetchone()[0]
            wac = store.db.execute("PRAGMA wal_autocheckpoint").fetchone()[0]
            flush_pragmas.append((csz, wac))
            return real_flush(prepared_batch, cp_cache=cp_cache)

        store.database.set_bulk_import_mode = _track_bulk
        col._flush_prepared_batch = _track_flush
        col.scan_once()

        assert [t[0] for t in transitions] == [True, False]
        assert flush_pragmas[0] == (DEFAULT_CACHE_SIZE_KIB, DEFAULT_WAL_AUTOCHECKPOINT)
        assert flush_pragmas[1] == (BULK_CACHE_SIZE_KIB, BULK_WAL_AUTOCHECKPOINT)
        assert store.db.execute("PRAGMA cache_size").fetchone()[0] == DEFAULT_CACHE_SIZE_KIB
        assert store.db.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == DEFAULT_WAL_AUTOCHECKPOINT
        assert store.db.execute("PRAGMA busy_timeout").fetchone()[0] == DEFAULT_BUSY_TIMEOUT_MS
        wal_path = (tmp_path / "bulk.sqlite3").with_name("bulk.sqlite3-wal")
        assert not wal_path.exists() or wal_path.stat().st_size == 0
        assert store.db.execute("SELECT count(*) FROM messages").fetchone()[0] == 70
        for i in (0, 24, 25, 34):
            assert store.search_context(pid, f"bulk_mode_p6_{i}_1")["items"]

        # Zero-event mtime_racy re-verification scan must not activate bulk mode.
        transitions.clear()
        col.scan_once()
        assert transitions == []

        # Aged clean warm rescan must also not activate bulk mode.
        past = time.time() - 2.0
        for fp in logs.glob("b*.jsonl"):
            os.utime(fp, (past, past))
        transitions.clear()
        col.scan_once()
        assert transitions == []

    # Exception escaping _scan_sources after batch #1 must still restore default pragmas via finally.
    with closing(HubStore(tmp_path / "bulk_abort.sqlite3")) as store:
        pid = store.create_project("BulkAbortProj", [str(repo)])
        col = Collector(store, [Source("codex", str(logs), pid)])
        real_flush = col._flush_prepared_batch
        flushes = 0

        def _raise_on_second(prepared_batch, *, cp_cache=None):
            nonlocal flushes
            flushes += 1
            if flushes == 2:
                assert store.db.execute("PRAGMA cache_size").fetchone()[0] == BULK_CACHE_SIZE_KIB
                assert store.db.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == BULK_WAL_AUTOCHECKPOINT
                raise RuntimeError("boom on batch 2")
            return real_flush(prepared_batch, cp_cache=cp_cache)

        col._flush_prepared_batch = _raise_on_second
        with pytest.raises(RuntimeError, match="boom on batch 2"):
            col.scan_once()
        assert store.db.execute("PRAGMA cache_size").fetchone()[0] == DEFAULT_CACHE_SIZE_KIB
        assert store.db.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == DEFAULT_WAL_AUTOCHECKPOINT
        assert store.db.execute("PRAGMA busy_timeout").fetchone()[0] == DEFAULT_BUSY_TIMEOUT_MS

    # Stop signal after batch #1 must also restore default pragmas via finally.
    with closing(HubStore(tmp_path / "bulk_stop.sqlite3")) as store:
        pid = store.create_project("BulkStopProj", [str(repo)])
        col = Collector(store, [Source("codex", str(logs), pid)])
        real_flush = col._flush_prepared_batch
        flushes = 0

        def _stop_on_second(prepared_batch, *, cp_cache=None):
            nonlocal flushes
            flushes += 1
            res = real_flush(prepared_batch, cp_cache=cp_cache)
            if flushes == 2:
                assert store.db.execute("PRAGMA cache_size").fetchone()[0] == BULK_CACHE_SIZE_KIB
                col.stop.set()
            return res

        col._flush_prepared_batch = _stop_on_second
        col.scan_once()
        assert store.db.execute("PRAGMA cache_size").fetchone()[0] == DEFAULT_CACHE_SIZE_KIB
        assert store.db.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == DEFAULT_WAL_AUTOCHECKPOINT
        assert store.db.execute("PRAGMA busy_timeout").fetchone()[0] == DEFAULT_BUSY_TIMEOUT_MS
