"""Phase P2 correctness & recovery regression tests (fail-first -> fix -> pass)."""

from __future__ import annotations

import asyncio
from contextlib import closing, suppress
import json
import time

from memory_hub.ingestion import collector as collector_mod
from memory_hub.ingestion.collector import Collector
from memory_hub.models import Source
from memory_hub.storage.store import HubStore


def _ag_line(rec_type: str, source: str, step_index: int, content: str) -> str:
    return (
        json.dumps(
            {
                "type": rec_type,
                "source": source,
                "step_index": step_index,
                "created_at": f"2027-01-02T00:00:{step_index:02d}Z",
                "content": content,
            },
            ensure_ascii=False,
        )
        + "\n"
    )


def _setup_antigravity_source(tmp_path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = (tmp_path / "ag_logs").resolve()
    conv = logs / "conv-p2-001"
    conv.mkdir(parents=True)
    (conv / "metadata.json").write_text(
        json.dumps({"workspace_paths": [str(repo)]}, ensure_ascii=False),
        encoding="utf-8",
    )
    body = (
        _ag_line("USER_INPUT", "USER_EXPLICIT", 0, "Antigravity prompt p2ag_user")
        + _ag_line("PLANNER_RESPONSE", "MODEL", 1, "Antigravity answer p2ag_model")
    )
    (conv / "transcript.jsonl").write_text(body, encoding="utf-8")
    # Sibling transcript_full.jsonl must NOT cause duplicate messages.
    (conv / "transcript_full.jsonl").write_text(body, encoding="utf-8")
    return repo, logs


def test_antigravity_captures_when_registry_flag_disabled_without_duplicates(tmp_path):
    repo, logs = _setup_antigravity_source(tmp_path)
    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pid = store.create_project("AGProj", [str(repo)])
        col = Collector(store, [Source("antigravity", str(logs), pid)], use_adapter_registry=False)
        col.scan_once()
        rows = store.db.execute(
            "SELECT role, text, native_key FROM messages WHERE project_id=? ORDER BY seq ASC",
            (pid,),
        ).fetchall()
        assert len(rows) == 2, f"Expected 2 unique Antigravity messages, got {len(rows)}: {rows}"
        assert [r["role"] for r in rows] == ["user", "assistant"]
        assert "p2ag_user" in rows[0]["text"]
        assert "p2ag_model" in rows[1]["text"]


def test_antigravity_emits_diagnostic_when_registry_is_none(tmp_path):
    repo, logs = _setup_antigravity_source(tmp_path)
    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pid = store.create_project("AGProj", [str(repo)])
        col = Collector(store, [Source("antigravity", str(logs), pid)], use_adapter_registry=False)
        col.registry = None
        col.scan_once()
        diags = [
            dict(r)
            for r in store.db.execute("SELECT status, detail, metadata FROM diagnostics").fetchall()
        ]
        assert any(
            d["status"] == "error" and "adapter_unavailable" in (d.get("metadata") or "")
            for d in diags
        ), f"Expected explicit adapter_unavailable error diagnostic, got: {diags}"


def _codex_meta(cwd: str, sid: str) -> str:
    return (
        json.dumps(
            {"type": "session_meta", "timestamp": "2027-01-02T00:00:00Z", "payload": {"id": sid, "cwd": cwd}},
            ensure_ascii=False,
        )
        + "\n"
    )


def _codex_msg(role: str, native_id: str, text: str, offset: int = 1) -> str:
    ctype = "input_text" if role == "user" else "output_text"
    return (
        json.dumps(
            {
                "type": "response_item",
                "timestamp": f"2027-01-02T00:00:{offset % 60:02d}Z",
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


async def test_watcher_exception_rebuilds_with_backoff_and_catches_up_when_roots_unchanged(tmp_path, monkeypatch):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = (tmp_path / "codex_logs").resolve()
    logs.mkdir()
    log_file = logs / "s1.jsonl"
    log_file.write_text(_codex_meta(str(repo), "s1") + _codex_msg("user", "m0", "initial_msg_p2", 1), encoding="utf-8")

    attempts = 0
    attempt2_ready = asyncio.Event()
    saw_error_diag = False

    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pid = store.create_project("WatchProj", [str(repo)])
        col = Collector(store, [Source("codex", str(logs), pid)], targeted_scheduling=True)
        col._watcher_backoff_base = 0.05
        col._watcher_backoff_max = 0.2

        async def _fake_awatch(*_paths, **_kwargs):
            nonlocal attempts, saw_error_diag
            attempts += 1
            if attempts == 1:
                # Append a message right as the watcher crashes (must recover via catch-up scan).
                with log_file.open("ab") as fh:
                    fh.write(_codex_msg("assistant", "m1", "during_crash_msg_p2", 2).encode("utf-8"))
                raise RuntimeError("simulated watchfiles overflow")
            row = store.db.execute("SELECT status FROM diagnostics WHERE source_id='watcher'").fetchone()
            saw_error_diag = row is not None and row["status"] == "error"
            attempt2_ready.set()
            with log_file.open("ab") as fh:
                fh.write(_codex_msg("user", "m2", "after_rebuild_msg_p2", 3).encode("utf-8"))
            yield {(1, str(log_file))}
            while True:
                await asyncio.sleep(5)

        monkeypatch.setattr(collector_mod, "awatch", _fake_awatch)
        task = asyncio.create_task(col.run())
        try:
            await asyncio.wait_for(attempt2_ready.wait(), timeout=4.0)
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                cnt = store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid,)).fetchone()[0]
                if cnt == 3:
                    break
                await asyncio.sleep(0.05)
        finally:
            col.stop.set()
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=4.0)

        assert attempts >= 2, f"Expected watcher rebuild on unchanged roots, got {attempts} attempt(s)"
        assert saw_error_diag is True, "Expected watcher error diagnostic to be recorded on failure"
        diag_after = store.db.execute("SELECT status FROM diagnostics WHERE source_id='watcher'").fetchone()
        assert diag_after is None, f"Expected watcher diagnostic cleared after recovery, got {dict(diag_after)}"
        texts = [
            r[0]
            for r in store.db.execute("SELECT text FROM messages WHERE project_id=? ORDER BY seq ASC", (pid,)).fetchall()
        ]
        assert texts == ["initial_msg_p2", "during_crash_msg_p2", "after_rebuild_msg_p2"]


async def test_watcher_backoff_is_rate_limited_on_repeated_failures(tmp_path, monkeypatch):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = (tmp_path / "codex_logs").resolve()
    logs.mkdir()
    attempt_times: list[float] = []
    done = asyncio.Event()

    async def _flaky_awatch(*_paths, **_kwargs):
        attempt_times.append(time.monotonic())
        if len(attempt_times) < 3:
            raise RuntimeError(f"boom {len(attempt_times)}")
        done.set()
        if False:
            yield set()
        while True:
            await asyncio.sleep(5)

    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pid = store.create_project("BackoffProj", [str(repo)])
        col = Collector(store, [Source("codex", str(logs), pid)], targeted_scheduling=True)
        col._watcher_backoff_base = 0.08
        col._watcher_backoff_max = 0.4
        monkeypatch.setattr(collector_mod, "awatch", _flaky_awatch)
        task = asyncio.create_task(col.run())
        try:
            await asyncio.wait_for(done.wait(), timeout=5.0)
        finally:
            col.stop.set()
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=4.0)

    assert len(attempt_times) == 3
    gap1 = attempt_times[1] - attempt_times[0]
    gap2 = attempt_times[2] - attempt_times[1]
    assert gap1 >= 0.06, f"First retry too tight: {gap1:.3f}s"
    assert gap2 >= 0.12, f"Second retry did not back off: gap1={gap1:.3f}s gap2={gap2:.3f}s"
