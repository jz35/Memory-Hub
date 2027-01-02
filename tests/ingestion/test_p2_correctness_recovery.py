"""Phase P2 correctness & recovery regression tests (fail-first -> fix -> pass)."""

from __future__ import annotations

import asyncio
from contextlib import closing, suppress
import json
from pathlib import Path
import sqlite3
import time

import pytest
import zstandard as zstd

from memory_hub.ingestion import collector as collector_mod
from memory_hub.ingestion.collector import Collector
from memory_hub.ingestion.custom_sources import preview_agent_source
from memory_hub.ingestion.discovery import DiscoveryManager
from memory_hub.models import Source
from memory_hub.storage.store import HubStore

CUSTOM_TOOL = "custom-0123456789abcdef0123456789abcdef"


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


def test_pause_mid_batch_aborts_commit_without_advancing_checkpoint(tmp_path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = (tmp_path / "codex_logs").resolve()
    logs.mkdir()
    log_file = logs / "s1.jsonl"
    log_file.write_text(
        _codex_meta(str(repo), "s1") + _codex_msg("user", "m0", "pause_mid_batch_p2", 1),
        encoding="utf-8",
    )

    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pid = store.create_project("PauseProj", [str(repo)])
        col = Collector(store, [Source("codex", str(logs), pid)], targeted_scheduling=True)
        adapter = col.registry.get_capture("codex")
        orig_read = adapter.read

        def _pause_during_read(*args, **kwargs):
            batch = orig_read(*args, **kwargs)
            store.pause(pid, True)
            return batch

        adapter.read = _pause_during_read
        col.scan_once()

        # Zero messages persisted and checkpoint NOT advanced.
        assert store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid,)).fetchone()[0] == 0
        key = col.key(Source("codex", str(logs), pid), log_file)
        assert store.checkpoint(key) == {}
        diag = store.db.execute("SELECT status FROM diagnostics WHERE source_id=?", (key,)).fetchone()
        assert diag is not None and diag["status"] == "paused"

        # Restore adapter & resume project -> next scan ingests cleanly once.
        adapter.read = orig_read
        store.pause(pid, False)
        col.scan_once()
        assert store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid,)).fetchone()[0] == 1


def test_revocation_mid_backlog_purges_scheduler_and_blocks_commit(tmp_path):
    from memory_hub.ingestion.discovery import DiscoveryManager

    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = (tmp_path / "codex_logs").resolve()
    logs.mkdir()
    files = []
    for i in range(3):
        fp = logs / f"s{i}.jsonl"
        fp.write_text(
            _codex_meta(str(repo), f"s{i}") + _codex_msg("user", f"m{i}", f"revoke_msg_{i}", i + 1),
            encoding="utf-8",
        )
        files.append(fp)

    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pid = store.create_project("RevokeProj", [str(repo)])
        discovery = DiscoveryManager(store)
        reg = discovery.register(pid, "codex", str(logs), include_history=True)
        col = Collector(store, [], discovery=discovery, targeted_scheduling=True)

        # Enqueue all 3 discovered paths under the shared root source_key into TargetedScheduler backlog.
        discovered = discovery.sources()
        assert discovered
        shared_key = f"codex:{logs.resolve()}"
        col.scheduler.enqueue(str(files[0].resolve()), shared_key, str(logs), priority="live")
        col.scheduler.enqueue(str(files[1].resolve()), shared_key, str(logs), priority="live")
        col.scheduler.enqueue(str(files[2].resolve()), shared_key, str(logs), priority="backfill")
        assert col.scheduler.stats()["total_queued"] == 3

        # Revoke root mid-backlog before sync_targeted runs.
        store.db.execute("UPDATE discovery_roots SET enabled=0 WHERE id=?", (reg["id"],))
        col.sync_targeted(max_files=1)

        assert col.scheduler.stats()["total_queued"] == 0
        assert store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid,)).fetchone()[0] == 0

        # Also test mid-read revocation after adapter.read() returns events.
        store.db.execute("UPDATE discovery_roots SET enabled=1 WHERE id=?", (reg["id"],))
        src_list = discovery.sources()
        assert src_list
        target_src = src_list[0]
        adapter = col.registry.get_capture("codex")
        orig_read = adapter.read

        def _revoke_during_read(*args, **kwargs):
            batch = orig_read(*args, **kwargs)
            store.db.execute("UPDATE discovery_roots SET enabled=0 WHERE id=?", (reg["id"],))
            return batch

        adapter.read = _revoke_during_read
        col._sync(target_src, Path(target_src.path))
        assert store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid,)).fetchone()[0] == 0
        key = col.key(target_src, Path(target_src.path))
        assert store.checkpoint(key) == {}

        # Re-enable root -> next scan ingests all 3 files cleanly once.
        adapter.read = orig_read
        store.db.execute("UPDATE discovery_roots SET enabled=1 WHERE id=?", (reg["id"],))
        col.scan_once()
        assert store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid,)).fetchone()[0] == 3


def _custom_spec() -> dict:
    return {
        "version": 1,
        "source": {"name": "P2 Custom", "format": "jsonl", "routing": "cwd"},
        "fields": {
            "session_id": "conversation.id",
            "role": "speaker.role",
            "text": "message.text",
            "cwd": "workspace.cwd",
            "message_id": "message.id",
            "timestamp": "created_at",
        },
        "roles": {"human": "user", "model": "assistant"},
        "visible_when": {"field": "visibility.public", "equals": True},
    }


def _header_for(tool: str, sid: str, cwd: str) -> str:
    if tool == "codex":
        return _codex_meta(cwd, sid)
    return ""


def _msg_for(tool: str, sid: str, cwd: str, role: str, idx: int, text: str) -> str:
    ts = f"2027-01-02T00:01:{idx % 60:02d}Z"
    nid = f"p2-{sid}-{idx}"
    if tool == "codex":
        return _codex_msg(role, nid, text, idx + 1)
    if tool == "claude":
        return (
            json.dumps(
                {
                    "type": role,
                    "timestamp": ts,
                    "sessionId": sid,
                    "cwd": cwd,
                    "uuid": nid,
                    "message": {"role": role, "content": [{"type": "text", "text": text}]},
                },
                ensure_ascii=False,
            )
            + "\n"
        )
    if tool == "cursor":
        return (
            json.dumps(
                {
                    "type": role,
                    "uuid": nid,
                    "timestamp": ts,
                    "cwd": cwd,
                    "session_id": sid,
                    "message": {"role": role, "content": text},
                },
                ensure_ascii=False,
            )
            + "\n"
        )
    if tool == "antigravity":
        return _ag_line(
            "USER_INPUT" if role == "user" else "PLANNER_RESPONSE",
            "USER_EXPLICIT" if role == "user" else "MODEL",
            idx,
            text,
        )
    return (
        json.dumps(
            {
                "conversation": {"id": sid},
                "speaker": {"role": "human" if role == "user" else "model"},
                "message": {"id": nid, "text": text},
                "workspace": {"cwd": cwd},
                "visibility": {"public": True},
                "created_at": ts,
            },
            ensure_ascii=False,
        )
        + "\n"
    )


def _make_source_for(tool: str, store: HubStore, pid: str, logs: Path) -> Source:
    if tool == CUSTOM_TOOL:
        st = logs.stat()
        identity = f"{st.st_dev}:{st.st_ino}"
        store.db.execute(
            "INSERT OR REPLACE INTO discovery_roots(id,project_id,tool,root,identity,enabled,created) "
            "VALUES(?,?,?,?,?,1,0.0)",
            ("p2-custom-root", pid, tool, str(logs), identity),
        )
        return Source(
            tool,
            str(logs),
            pid,
            project_filter=(pid,),
            authorized_root=str(logs),
            root_identity=identity,
            custom_spec=_custom_spec(),
        )
    return Source(tool, str(logs), pid)


@pytest.mark.parametrize("tool", ["codex", "claude", "cursor", "antigravity", CUSTOM_TOOL])
def test_all_five_sources_lifecycle_half_line_oversized_and_rotation(tmp_path, tool):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = (tmp_path / f"logs_{tool[:6]}").resolve()
    logs.mkdir()
    sid = "sess01"
    if tool == "antigravity":
        conv = logs / sid
        conv.mkdir()
        (conv / "metadata.json").write_text(json.dumps({"workspace_paths": [str(repo)]}), encoding="utf-8")
        log_file = conv / "transcript.jsonl"
    else:
        log_file = logs / f"{sid}.jsonl"

    initial = _header_for(tool, sid, str(repo)) + _msg_for(tool, sid, str(repo), "user", 0, "p2_init_ok")
    log_file.write_text(initial, encoding="utf-8")

    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pid = store.create_project("MatrixProj", [str(repo)])
        src = _make_source_for(tool, store, pid, logs)
        col = Collector(store, [src], record_limit=1024)

        # Initial import + idempotent replay
        col.scan_once()
        col.scan_once()
        assert store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid,)).fetchone()[0] == 1

        # Half-line append -> must hold without premature commit
        full_second = _msg_for(tool, sid, str(repo), "assistant", 1, "p2_half_complete")
        split = len(full_second) // 2
        with log_file.open("ab") as fh:
            fh.write(full_second[:split].encode("utf-8"))
        col.scan_once()
        assert store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid,)).fetchone()[0] == 1

        # Complete half-line -> exact +1 message
        with log_file.open("ab") as fh:
            fh.write(full_second[split:].encode("utf-8"))
        col.scan_once()
        assert store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid,)).fetchone()[0] == 2

        # Unknown/non-dialogue format record must never become a user message
        if tool == "cursor":
            # Cursor strict schema rejects unknown types cleanly with an error diagnostic
            # (never crashing scan_once or turning into a user message); known metadata turn_ended is ignored.
            unknown_probe = logs / "unknown_probe.jsonl"
            unknown_probe.write_bytes(b'{"type":"event_msg","payload":{"note":"not_visible"}}\n')
            col.scan_once()
            assert store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid,)).fetchone()[0] == 2
            unk_key = col.key(src, unknown_probe)
            unk_diag = store.db.execute("SELECT status FROM diagnostics WHERE source_id=?", (unk_key,)).fetchone()
            assert unk_diag is not None and unk_diag["status"] == "error"
            unknown_probe.unlink()
            with log_file.open("ab") as fh:
                fh.write(b'{"type":"turn_ended"}\n')
        else:
            with log_file.open("ab") as fh:
                fh.write(b'{"type":"event_msg","payload":{"note":"not_visible"}}\n')
        col.scan_once()
        assert store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid,)).fetchone()[0] == 2

        # Oversized record (> 1024 bytes) skipped cleanly; following valid line preserved
        oversized = _msg_for(tool, sid, str(repo), "user", 2, "X" * 1600)
        after_big = _msg_for(tool, sid, str(repo), "assistant", 3, "p2_after_big")
        with log_file.open("ab") as fh:
            fh.write(oversized.encode("utf-8") + after_big.encode("utf-8"))
        col.scan_once()
        texts = [
            r[0]
            for r in store.db.execute("SELECT text FROM messages WHERE project_id=? ORDER BY seq ASC", (pid,)).fetchall()
        ]
        assert "p2_after_big" in texts
        assert all(len(t) < 1200 for t in texts)

        # Truncation / replacement rotation
        rotated = _header_for(tool, sid, str(repo)) + _msg_for(tool, sid, str(repo), "user", 10, "p2_rotated_new")
        log_file.write_text(rotated, encoding="utf-8")
        col.scan_once()
        if tool == CUSTOM_TOOL:
            # Custom JSONL logs are append-only; rewrite/truncation must be quarantined safely.
            key = col.key(src, log_file)
            diag = store.db.execute("SELECT status FROM diagnostics WHERE source_id=?", (key,)).fetchone()
            assert diag is not None and diag["status"] == "quarantined"
        else:
            texts_after = [
                r[0]
                for r in store.db.execute("SELECT text FROM messages WHERE project_id=? ORDER BY seq ASC", (pid,)).fetchall()
            ]
            assert "p2_rotated_new" in texts_after


def test_codex_jsonl_to_zst_archive_switch_preserves_continuity(tmp_path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = (tmp_path / "codex_arch").resolve()
    logs.mkdir()
    raw_file = logs / "s_arch.jsonl"
    raw_text = (
        _codex_meta(str(repo), "s_arch")
        + _codex_msg("user", "a0", "before_archive_msg", 1)
        + _codex_msg("assistant", "a1", "second_archive_msg", 2)
    )
    raw_file.write_text(raw_text, encoding="utf-8")

    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pid = store.create_project("ArchProj", [str(repo)])
        col = Collector(store, [Source("codex", str(logs), pid)])
        col.scan_once()
        assert store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid,)).fetchone()[0] == 2

        # Compress original + append one more message into .jsonl.zst, remove .jsonl
        full_text = raw_text + _codex_msg("user", "a2", "after_zst_switch_msg", 3)
        zst_file = logs / "s_arch.jsonl.zst"
        zst_file.write_bytes(zstd.ZstdCompressor().compress(full_text.encode("utf-8")))
        raw_file.unlink()

        col.scan_once()
        texts = [
            r[0]
            for r in store.db.execute("SELECT text FROM messages WHERE project_id=? ORDER BY seq ASC", (pid,)).fetchall()
        ]
        assert texts == ["before_archive_msg", "second_archive_msg", "after_zst_switch_msg"]


def test_cursor_txt_recovery_and_parser_upgrade_idempotent(tmp_path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = (tmp_path / "cursor_txt").resolve()
    logs.mkdir()
    txt_file = logs / "chat.txt"
    txt_file.write_text(
        "user:\n<user_query>cursor_txt_prompt_p2</user_query>\nassistant:\ncursor_txt_reply_p2\n",
        encoding="utf-8",
    )

    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pid = store.create_project("CursorTxtProj", [str(repo)])
        src = Source("cursor", str(logs), pid)
        col = Collector(store, [src])
        col.scan_once()
        key = col.key(src, txt_file)
        cp = store.checkpoint(key)
        # Simulate older parser_version=1 checkpoint triggering replay upgrade
        cp["parser_version"] = 1
        store.save_checkpoint(key, cp)
        col.scan_once()
        rows = store.db.execute(
            "SELECT role, text FROM messages WHERE project_id=? ORDER BY seq ASC", (pid,)
        ).fetchall()
        assert [(r["role"], r["text"]) for r in rows] == [
            ("user", "cursor_txt_prompt_p2"),
            ("assistant", "cursor_txt_reply_p2"),
        ]


def test_custom_jsonl_rejects_invalid_declarative_specs(tmp_path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = (tmp_path / "custom_bad").resolve()
    logs.mkdir()
    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pid = store.create_project("BadSpecProj", [str(repo)])
        discovery = DiscoveryManager(store)
        invalid_specs = [
            # Missing required text field
            {
                "version": 1,
                "name": "MissingText",
                "project_path": str(repo),
                "source": {"format": "jsonl", "root": str(logs), "routing": "cwd"},
                "fields": {"session_id": "sid", "role": "role"},
                "roles": {"user": "user"},
            },
            # Non-absolute source root
            {
                "version": 1,
                "name": "RelRoot",
                "project_path": str(repo),
                "source": {"format": "jsonl", "root": "relative/logs", "routing": "cwd"},
                "fields": {"session_id": "sid", "role": "role", "text": "text"},
                "roles": {"user": "user"},
            },
            # Unsupported field path syntax (script/expression attempt)
            {
                "version": 1,
                "name": "BadField",
                "project_path": str(repo),
                "source": {"format": "jsonl", "root": str(logs), "routing": "cwd"},
                "fields": {"session_id": "sid", "role": "role", "text": "a[0] + b"},
                "roles": {"user": "user"},
            },
        ]
        for bad in invalid_specs:
            with pytest.raises(ValueError):
                preview_agent_source(discovery, pid, bad)


def test_commit_failure_rollback_and_reopen_recovery(tmp_path, monkeypatch):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    logs = (tmp_path / "codex_fault").resolve()
    logs.mkdir()
    log_file = logs / "s_fault.jsonl"
    log_file.write_text(
        _codex_meta(str(repo), "s_fault")
        + _codex_msg("user", "f0", "batch1_msg_0", 1)
        + _codex_msg("assistant", "f1", "batch1_msg_1", 2),
        encoding="utf-8",
    )
    db_path = tmp_path / "hub.sqlite3"

    with closing(HubStore(db_path)) as store:
        pid = store.create_project("FaultProj", [str(repo)])
        src = Source("codex", str(logs), pid)
        col = Collector(store, [src])
        orig_save = store.save_checkpoint

        def _boom(*_args, **_kwargs):
            raise sqlite3.OperationalError("injected commit failure")

        monkeypatch.setattr(store, "save_checkpoint", _boom)
        col.scan_once()
        # Whole transaction must roll back cleanly: 0 messages, empty checkpoint.
        assert store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid,)).fetchone()[0] == 0
        assert store.checkpoint(col.key(src, log_file)) == {}

        # Remove fault & recover batch 1 cleanly.
        monkeypatch.setattr(store, "save_checkpoint", orig_save)
        col.scan_once()
        assert store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid,)).fetchone()[0] == 2

    # Simulate restart / DB reopen + append batch 2.
    with log_file.open("ab") as fh:
        fh.write(_codex_msg("user", "f2", "batch2_after_reopen", 3).encode("utf-8"))
    with closing(HubStore(db_path)) as reopened:
        col2 = Collector(reopened, [Source("codex", str(logs), pid)])
        col2.scan_once()
        texts = [
            r[0]
            for r in reopened.db.execute(
                "SELECT text FROM messages WHERE project_id=? ORDER BY seq ASC", (pid,)
            ).fetchall()
        ]
        assert texts == ["batch1_msg_0", "batch1_msg_1", "batch2_after_reopen"]
