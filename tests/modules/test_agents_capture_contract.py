"""Shared contract test suite and offline parity verification for Codex, Claude Code, and Cursor."""

from contextlib import closing
import json

import pytest
import zstandard as zstd

from memory_hub.ingestion.collector import Collector
from memory_hub.models import Source
from memory_hub.modules.agents.public import (
    AdapterSource,
    Checkpoint,
    build_default_agent_registry,
    check_cursor_compatibility,
    checkpoint_from_legacy_dict,
    checkpoint_to_legacy_dict,
    collect_adapter_events,
    compare_event_sequences,
    from_legacy_source,
    legacy_source_key,
    stable_event_id,
    to_legacy_source,
)
from memory_hub.storage.store import HubStore


def _write_codex_sample(folder, project_dir, *, compress=False):
    lines = [
        json.dumps(
            {
                "type": "session_meta",
                "timestamp": "2026-12-20T01:00:00Z",
                "payload": {
                    "id": "cx-1",
                    "cwd": str(project_dir),
                    "source": {"subagent": {"thread_spawn": {"parent_thread_id": "cx-parent", "agent_nickname": "helper"}}},
                },
            }
        ),
        json.dumps(
            {
                "type": "response_item",
                "timestamp": "2026-12-20T01:00:01Z",
                "payload": {"type": "reasoning", "summary": [{"type": "summary_text", "text": "hidden thought"}]},
            }
        ),
        json.dumps(
            {
                "type": "response_item",
                "timestamp": "2026-12-20T01:00:02Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "id": "cx-m1",
                    "content": [{"type": "input_text", "text": "hello codex"}],
                },
            }
        ),
        json.dumps(
            {
                "type": "response_item",
                "timestamp": "2026-12-20T01:00:03Z",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "id": "cx-m2",
                    "content": [{"type": "output_text", "text": "hi from codex"}],
                },
            }
        ),
        json.dumps(
            {
                "type": "response_item",
                "timestamp": "2026-12-20T01:00:04Z",
                "payload": {
                    "type": "function_call",
                    "name": "pytest",
                    "call_id": "call-1",
                    "arguments": '{"cmd":"pytest"}',
                },
            }
        ),
    ]
    raw = ("\n".join(lines) + "\n").encode("utf-8")
    if compress:
        path = folder / "cx-compressed.jsonl.zst"
        path.write_bytes(zstd.ZstdCompressor(level=3).compress(raw))
        return path
    path = folder / "cx-1.jsonl"
    path.write_bytes(raw)
    return path


def _write_claude_sample(folder, project_dir):
    lines = [
        "{bad json line",
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-12-20T02:00:00Z",
                "sessionId": "cl-1",
                "cwd": str(project_dir),
                "uuid": "u1",
                "message": {"role": "user", "content": [{"type": "text", "text": "hello claude"}]},
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-12-20T02:00:01Z",
                "sessionId": "cl-1",
                "cwd": str(project_dir),
                "uuid": "u2",
                "isSidechain": True,
                "message": {"role": "assistant", "content": [{"type": "text", "text": "sidechain hidden"}]},
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-12-20T02:00:02Z",
                "sessionId": "cl-1",
                "cwd": str(project_dir),
                "uuid": "u3",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "running check"},
                        {"type": "tool_use", "id": "tu-1", "name": "bash", "input": {"cmd": "ls"}},
                    ],
                },
            }
        ),
    ]
    path = folder / "cl-1.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_cursor_sample(folder, project_dir):
    lines = [
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-12-20T03:00:00Z",
                "session_id": "cu-1",
                "cwd": str(project_dir),
                "uuid": "c1",
                "message": {"role": "user", "content": "<user_query>\ncheck ttl\n</user_query>"},
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-12-20T03:00:01Z",
                "session_id": "cu-1",
                "cwd": str(project_dir),
                "uuid": "c2",
                "message": {"role": "assistant", "content": "ttl is 300s"},
            }
        ),
    ]
    path = folder / "cu-1.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("agent_id", ["codex", "claude", "cursor"])
def test_shared_capture_adapter_contract_and_legacy_parity(tmp_path, agent_id):
    registry = build_default_agent_registry()
    adapter = registry.get_capture(agent_id)
    proj = tmp_path / "proj"
    proj.mkdir()
    src_dir = tmp_path / "src" / agent_id
    src_dir.mkdir(parents=True)

    if agent_id == "codex":
        _write_codex_sample(src_dir, proj)
    elif agent_id == "claude":
        _write_claude_sample(src_dir, proj)
    else:
        _write_cursor_sample(src_dir, proj)

    # discover + watch_spec
    discovered = adapter.discover((str(src_dir),))
    assert len(discovered) == 1
    source = discovered[0]
    spec = adapter.watch_spec(source)
    assert spec.agent_id == agent_id and spec.include_globs

    # enumerate + resolve
    sessions = adapter.enumerate(source)
    assert len(sessions) == 1
    hint = adapter.resolve(source, sessions[0])
    assert hint.confidence == "exact" and hint.cwd == str(proj)

    # Small max_bytes exercises multi-batch has_more loop without mutating checkpoints
    events, checkpoints, diagnostics = collect_adapter_events(adapter, source, max_bytes=120)
    assert len(events) >= 2
    assert len(checkpoints) == 1
    cp = next(iter(checkpoints.values()))
    assert cp.cursor_version == adapter.cursor_version
    assert check_cursor_compatibility(cp, adapter.cursor_version, adapter.compatible_cursor_versions) == (
        True,
        "compatible",
    )
    if agent_id == "claude":
        assert any(d["code"] == "invalid_transcript" for d in diagnostics)
    if agent_id == "codex":
        assert sessions[0].kind == "subagent" and sessions[0].parent_session_id == "cx-parent"

    # Legacy compat round-trip
    leg_src = to_legacy_source(source)
    assert from_legacy_source(leg_src).agent_id == agent_id
    legacy_cp_dict = checkpoint_to_legacy_dict(cp)
    wrapped_cp = checkpoint_from_legacy_dict(cp.source_key, agent_id, legacy_cp_dict)
    assert wrapped_cp is not None and wrapped_cp.offset == cp.offset

    # Offline parity comparison against unmodified legacy Collector + HubStore
    with closing(HubStore(tmp_path / f"parity-{agent_id}.sqlite3")) as hub:
        pid = hub.create_project("proj", [str(proj)])
        Collector(hub, [Source(agent_id, str(src_dir))]).scan_once()
        rows = hub.db.execute(
            "SELECT s.source_session_id, m.role, m.text "
            "FROM messages m JOIN sessions s ON s.id=m.session_id "
            "WHERE m.project_id=? ORDER BY m.position, m.seq",
            (pid,),
        ).fetchall()
        expected = [(r[0], r[1], r[2]) for r in rows]

    parity = compare_event_sequences(expected, events)
    assert parity["matched"] is True, parity


def test_codex_compressed_archive_and_cursor_text_snapshot(tmp_path):
    registry = build_default_agent_registry()
    proj = tmp_path / "proj"
    proj.mkdir()

    # Codex .jsonl.zst
    cx_dir = tmp_path / "cx"
    cx_dir.mkdir()
    _write_codex_sample(cx_dir, proj, compress=True)
    cx_adapter = registry.get_capture("codex")
    cx_source = AdapterSource(agent_id="codex", path=str(cx_dir))
    cx_sessions = cx_adapter.enumerate(cx_source)
    assert len(cx_sessions) == 1 and cx_sessions[0].compressed is True
    cx_events, cx_cps, _ = collect_adapter_events(cx_adapter, cx_source)
    assert len(cx_events) == 3
    assert next(iter(cx_cps.values())).cursor["storage"] == "zstd"

    # Cursor .txt snapshot
    cu_dir = tmp_path / "cu"
    cu_dir.mkdir()
    txt = cu_dir / "chat.txt"
    txt.write_text("user:\n<user_query>hello</user_query>\n\nassistant:\nworld\n", encoding="utf-8")
    cu_adapter = registry.get_capture("cursor")
    cu_source = AdapterSource(agent_id="cursor", path=str(cu_dir))
    cu_sessions = cu_adapter.enumerate(cu_source)
    b1 = cu_adapter.read(cu_source, cu_sessions[0])
    assert [(e.role, e.content) for e in b1.events] == [("user", "hello"), ("assistant", "world")]
    b2 = cu_adapter.read(cu_source, cu_sessions[0], b1.candidate_checkpoint)
    assert b2.events == ()


def test_stable_event_id_partial_line_and_cursor_compatibility(tmp_path):
    assert stable_event_id("k", 1, 20, 0, "native-1") == "native-1"
    id1 = stable_event_id("k", 1, 20, 0, "")
    id2 = stable_event_id("k", 1, 20, 1, "")
    assert id1 != id2 and "g1:off20" in id1

    old_cp = Checkpoint(source_key="k", adapter_id="codex", cursor_version=99, offset=10)
    assert check_cursor_compatibility(old_cp, 1, (1,)) == (False, "rebuild_required")

    # Partial trailing line must not advance checkpoint offset
    proj = tmp_path / "proj"
    proj.mkdir()
    src_dir = tmp_path / "cx"
    src_dir.mkdir()
    log = src_dir / "part.jsonl"
    first = json.dumps({"type": "session_meta", "payload": {"id": "s1", "cwd": str(proj)}}) + "\n"
    second = json.dumps(
        {
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "id": "m1", "content": [{"type": "input_text", "text": "ok"}]},
        }
    ) + "\n"
    partial = '{"type":"response_item","payload":{"type":"message","role":"ass'
    log.write_bytes((first + second + partial).encode("utf-8"))

    adapter = build_default_agent_registry().get_capture("codex")
    source = AdapterSource(agent_id="codex", path=str(src_dir))
    session = adapter.enumerate(source)[0]
    batch = adapter.read(source, session)
    assert len(batch.events) == 1
    assert batch.candidate_checkpoint.offset == len((first + second).encode("utf-8"))
    assert batch.candidate_checkpoint.source_key == legacy_source_key("codex", log)
