"""Phase P2 correctness & recovery regression tests (fail-first -> fix -> pass)."""

from __future__ import annotations

from contextlib import closing
import json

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
