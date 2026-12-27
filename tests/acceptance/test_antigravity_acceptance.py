"""Antigravity end-to-end acceptance gate for Memory Hub v0.8.0 (synthetic fixtures only)."""

from __future__ import annotations

from contextlib import closing
import json

from memory_hub.ingestion.collector import Collector
from memory_hub.models import Source
from memory_hub.modules.agents.public import (
    ProjectCapabilityContext,
    build_default_agent_registry,
    evaluate_project_capabilities,
)
from memory_hub.modules.handoff.public import (
    EvidenceItem,
    RequirementVersion,
    SqliteHandoffPort,
    StructuredHandoff,
    WorkspaceBinding,
    build_batch_evidence_use_case,
)
from memory_hub.storage.store import HubStore


class _CountingCollector(Collector):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.iter_logs_calls = 0

    def _iter_logs(self, source, root, archive):
        self.iter_logs_calls += 1
        yield from super()._iter_logs(source, root, archive)


def _jsonl(records: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)


def test_antigravity_v080_full_acceptance(tmp_path):
    ag_root = tmp_path / "ag-brain"
    proj_a_dir = (tmp_path / "repo-alpha").resolve()
    proj_b_dir = (tmp_path / "repo-beta").resolve()
    proj_c_dir = (tmp_path / "repo-unauth").resolve()
    for d in (proj_a_dir, proj_b_dir, proj_c_dir):
        d.mkdir(parents=True)

    # 1. Deep .system_generated/logs layout with sibling transcript_full.jsonl dedup.
    conv_a = ag_root / "conv-alpha-001"
    logs_a = conv_a / ".system_generated" / "logs"
    logs_a.mkdir(parents=True)
    (conv_a / "metadata.json").write_text(json.dumps({"workspace_paths": [str(proj_a_dir)]}), encoding="utf-8")
    transcript_a = logs_a / "transcript.jsonl"
    transcript_a.write_text(
        _jsonl(
            [
                {"id": "ag-a1", "role": "user", "text": "alphaagunique verify deep layout correlation"},
                {"type": "unknown_telemetry_event", "payload": {"k": 1}},
                {"id": "ag-a2", "role": "assistant", "content": "confirmed alphaagunique in deep layout"},
            ]
        ),
        encoding="utf-8",
    )
    # Duplicate sibling transcript_full.jsonl MUST NOT be ingested twice.
    (logs_a / "transcript_full.jsonl").write_text(
        _jsonl([{"id": "ag-a1", "role": "user", "text": "alphaagunique duplicate full copy"}]),
        encoding="utf-8",
    )

    # 2. Ambiguous multi-workspace conversation -> must go to unassigned, never leak into Alpha/Beta.
    conv_ambig = ag_root / "conv-ambig-002"
    conv_ambig.mkdir(parents=True)
    (conv_ambig / "workspace.json").write_text(
        json.dumps({"active_workspaces": [str(proj_a_dir), str(proj_b_dir)]}), encoding="utf-8"
    )
    (conv_ambig / "transcript.jsonl").write_text(
        _jsonl([{"id": "ag-amb1", "role": "user", "text": "ambigagunique should stay unassigned"}]),
        encoding="utf-8",
    )

    # 3. Missing metadata conversation -> unassigned.
    conv_miss = ag_root / "conv-missing-003"
    conv_miss.mkdir(parents=True)
    (conv_miss / "transcript.jsonl").write_text(
        _jsonl([{"id": "ag-mis1", "role": "user", "text": "missingagunique orphan message"}]),
        encoding="utf-8",
    )

    # 4. Unauthorized project C -> must NOT appear in Alpha or Beta.
    conv_c = ag_root / "conv-unauth-004"
    conv_c.mkdir(parents=True)
    (conv_c / "metadata.json").write_text(json.dumps({"workspace_path": str(proj_c_dir)}), encoding="utf-8")
    (conv_c / "transcript.jsonl").write_text(
        _jsonl([{"id": "ag-c1", "role": "user", "text": "unauthagunique secret project"}]),
        encoding="utf-8",
    )

    db_path = tmp_path / "hub.sqlite3"
    with closing(HubStore(db_path)) as store:
        pid_a = store.create_project("Alpha", [str(proj_a_dir)])
        pid_b = store.create_project("Beta", [str(proj_b_dir)])
        source = Source("antigravity", str(ag_root))
        col = _CountingCollector(store, [source], targeted_scheduling=True)
        col.scan_once()

        # Verify exact project A ingestion, native_session_id, and dedup.
        alpha_msgs = store.db.execute(
            "SELECT id, session_id, text FROM messages WHERE project_id=? ORDER BY seq", (pid_a,)
        ).fetchall()
        assert len(alpha_msgs) == 2
        assert all(row["session_id"] == "antigravity:conv-alpha-001" for row in alpha_msgs)
        assert not any("duplicate full copy" in row["text"] for row in alpha_msgs)
        # Beta has zero messages; ambiguous/missing/unauth stay out of Alpha and Beta.
        assert store.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid_b,)).fetchone()[0] == 0
        assert store.search_context(pid_a, "ambigagunique")["items"] == []
        assert store.search_context(pid_a, "missingagunique")["items"] == []
        assert store.search_context(pid_a, "unauthagunique")["items"] == []
        # Unassigned holds ambiguous + missing + unmapped (exact count = 3).
        assert sum(r["count"] for r in store.list_unassigned()) == 3
        # Unknown event produced warning diagnostic without dropping following message.
        diags = store.status()["sources"]
        assert any(d["status"] == "warning" and "antigravity" in d["source_id"] for d in diags)

        # Targeted incremental append with partial trailing line held back until newline.
        partial = json.dumps({"id": "ag-a3", "role": "user", "text": "appendagunique live update"})
        with transcript_a.open("ab") as fh:
            fh.write(partial.encode("utf-8"))
        col.iter_logs_calls = 0
        assert col.enqueue_changed_paths([str(transcript_a)]) == 1
        col.sync_targeted()
        assert col.iter_logs_calls == 0
        assert store.search_context(pid_a, "appendagunique")["items"] == []

        with transcript_a.open("ab") as fh:
            fh.write(b"\n")
        assert col.enqueue_changed_paths([str(transcript_a)]) == 1
        col.sync_targeted()
        assert col.iter_logs_calls == 0
        hits = store.search_context(pid_a, "appendagunique")["items"]
        assert len(hits) == 1

        # P5 structured handoff batch evidence interoperability & project isolation.
        msg_id = alpha_msgs[0]["id"]
        hid = store.create_handoff(pid_a, "AG handoff", "Summary", ["step"], ["a.py"], "claude")["id"]
        SqliteHandoffPort(store).save_structured_handoff(
            StructuredHandoff(
                handoff_id=hid,
                project_id=pid_a,
                from_tool="codex",
                to_tool="claude",
                title="AG handoff",
                original_requirement_ref=msg_id,
                requirements=(RequirementVersion(1, "Verify AG evidence", msg_id),),
                constraints=("Keep scope in Alpha",),
                acceptance_criteria=("Evidence retrieved",),
                progress=(),
                next_steps=("Inspect message",),
                verified_facts=(EvidenceItem("fact", "AG fact verified", (msg_id,), "codex"),),
                hypotheses=(),
                decisions=(),
                failed_attempts=(),
                unknowns=(),
                files=("a.py",),
                binding=WorkspaceBinding(pid_a, "sha256:ag", git_head="ag-1"),
            )
        )
        batch = build_batch_evidence_use_case(store).execute(pid_a, hid, [msg_id])
        assert [i["ref"] for i in batch["items"]] == [msg_id]
        hid_b = store.create_handoff(pid_b, "Beta handoff", "Summary", [], [], "claude")["id"]
        batch_b = build_batch_evidence_use_case(store).execute(pid_b, hid_b, [msg_id])
        assert batch_b["items"] == [] and batch_b["missing_refs"] == [msg_id]

        # Capability matrix reflects real non-experimental Antigravity capabilities.
        caps = evaluate_project_capabilities(
            build_default_agent_registry(),
            ProjectCapabilityContext(
                project_id=pid_a,
                project_enabled=True,
                capture_sources={"antigravity": {"configured": True, "enabled": True, "has_messages": True}},
            ),
        )
        ag_cap = next(row for row in caps if row["agent_id"] == "antigravity")
        assert ag_cap["experimental"] is False
        assert ag_cap["capabilities"]["capture"]["effective"] is True
        assert ag_cap["capabilities"]["recall"]["effective"] is True
        assert ag_cap["capabilities"]["handoff"]["effective"] is True

    # Restart resume: reopen DB and confirm zero duplicates or loss.
    with closing(HubStore(db_path)) as reopened:
        col2 = Collector(reopened, [Source("antigravity", str(ag_root))], targeted_scheduling=True)
        col2.scan_once()
        assert reopened.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid_a,)).fetchone()[0] == 3
        # Pause project A -> revocation stops new collection.
        reopened.pause(pid_a)
        with transcript_a.open("ab") as fh:
            fh.write(_jsonl([{"id": "ag-a4", "role": "user", "text": "revokedagunique after pause"}]).encode("utf-8"))
        col2.scan_once()
        assert reopened.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid_a,)).fetchone()[0] == 3


def test_antigravity_real_format_summaries_db_truncation_discovery_and_handoff(tmp_path):
    """Verify real Antigravity step schema, conversation_summaries.db correlation, and full recovery."""
    import sqlite3
    from urllib.parse import quote
    from memory_hub.ingestion.discovery import DiscoveryManager

    ag_home = tmp_path / "antigravity"
    brain = ag_home / "brain"
    proj_dir = (tmp_path / "real-repo").resolve()
    other_dir = (tmp_path / "other-repo").resolve()
    for d in (brain, proj_dir, other_dir):
        d.mkdir(parents=True)

    def _to_file_uri(path) -> str:
        posix = path.as_posix()
        if len(posix) >= 2 and posix[1] == ":":
            return "file:///" + quote(posix[0] + ":", safe="") + quote(posix[2:], safe="/")
        return "file://" + quote(posix, safe="/")

    db_file = ag_home / "conversation_summaries.db"
    with sqlite3.connect(db_file) as con:
        con.execute(
            "CREATE TABLE conversation_summaries ("
            "conversation_id TEXT PRIMARY KEY, workspace_uris TEXT NOT NULL, parent_conversation_id TEXT NOT NULL DEFAULT '')"
        )
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
            ("conv-parent", json.dumps([_to_file_uri(proj_dir)]), ""),
        )
        # Child subagent inherits workspace from parent conversation.
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
            ("conv-child", "[]", "conv-parent"),
        )
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
            ("conv-other", json.dumps([_to_file_uri(other_dir)]), ""),
        )

    parent_logs = brain / "conv-parent" / ".system_generated" / "logs"
    parent_logs.mkdir(parents=True)
    full_reply = "Full recovered assistant reply " + ("x" * 120)
    (parent_logs / "transcript.jsonl").write_text(
        _jsonl([
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "created_at": "2026-12-27T01:00:00Z", "content": "realaguser check real format"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
             "created_at": "2026-12-27T01:00:01Z", "thinking": "internal thought", "tool_calls": [{"name": "read_file"}]},
            {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE",
             "created_at": "2026-12-27T01:00:02Z", "content": "tool output noise"},
            {"step_index": 3, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
             "created_at": "2026-12-27T01:00:03Z", "content": "system note"},
            {"step_index": 4, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE",
             "created_at": "2026-12-27T01:00:04Z", "content": "checkpoint summary"},
            {"step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
             "created_at": "2026-12-27T01:00:05Z", "content": "Truncated preview...", "truncated_fields": ["content"]},
        ]),
        encoding="utf-8",
    )
    (parent_logs / "transcript_full.jsonl").write_text(
        _jsonl([
            {"step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
             "created_at": "2026-12-27T01:00:05Z", "content": full_reply},
        ]),
        encoding="utf-8",
    )

    child_logs = brain / "conv-child" / ".system_generated" / "logs"
    child_logs.mkdir(parents=True)
    (child_logs / "transcript.jsonl").write_text(
        _jsonl([
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "created_at": "2026-12-27T01:01:00Z", "content": "childsubagent task prompt"},
        ]),
        encoding="utf-8",
    )

    other_logs = brain / "conv-other" / ".system_generated" / "logs"
    other_logs.mkdir(parents=True)
    (other_logs / "transcript.jsonl").write_text(
        _jsonl([
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "created_at": "2026-12-27T01:02:00Z", "content": "otherprojsecret should stay out"},
        ]),
        encoding="utf-8",
    )

    with closing(HubStore(tmp_path / "real.sqlite3")) as store:
        pid = store.create_project("RealProj", [str(proj_dir)])
        discovery = DiscoveryManager(store)
        discovery.register(pid, "antigravity", str(brain), include_history=True)
        col = Collector(store, [], discovery=discovery)
        col.scan_once()

        rows = store.db.execute(
            "SELECT session_id, role, text FROM messages WHERE project_id=? ORDER BY session_id, seq",
            (pid,),
        ).fetchall()
        assert [(r["session_id"], r["role"], r["text"]) for r in rows] == [
            ("antigravity:conv-child", "user", "childsubagent task prompt"),
            ("antigravity:conv-parent", "user", "realaguser check real format"),
            ("antigravity:conv-parent", "assistant", full_reply),
        ]
        # Verify child session lineage recorded cleanly.
        child_sess = store.db.execute(
            "SELECT kind, parent_session_id FROM sessions WHERE id='antigravity:conv-child'"
        ).fetchone()
        assert child_sess is not None
        assert child_sess["kind"] == "subagent"
        assert child_sess["parent_session_id"] == "antigravity:conv-parent"
        # No warning diagnostics from known non-message step types.
        diags = [d for d in store.status()["sources"] if d["status"] == "warning"]
        assert diags == []
        # Foreign project never imported.
        assert store.search_context(pid, "otherprojsecret")["items"] == []
        # Handoffs accept antigravity as both from_tool and to_tool.
        hid = store.create_handoff(pid, "AG handoff", "Body", ["step"], [], "antigravity", from_tool="codex")["id"]
        assert store.get_handoff(hid, project_id=pid)["to_tool"] == "antigravity"
        hid2 = store.create_handoff(pid, "From AG", "Body", [], [], "codex", from_tool="antigravity")["id"]
        assert store.get_handoff(hid2, project_id=pid)["from_tool"] == "antigravity"
