"""Unit tests for the pure handoff bounded context domain and application layers."""

from __future__ import annotations

import pytest

from memory_hub.modules.handoff.public import (
    DEFAULT_SNAPSHOT_BYTES_LIMIT,
    UNTRUSTED_HANDOFF_NOTICE,
    BatchQueryEvidenceUseCase,
    EvidenceItem,
    GetStructuredHandoffUseCase,
    RequirementVersion,
    StructuredHandoff,
    WorkspaceBinding,
    pack_handoff_payload,
    rebuild_chained_handoff,
    revalidate_binding,
)


def _sample_handoff(**overrides) -> StructuredHandoff:
    base = {
        "handoff_id": "h-1",
        "project_id": "proj-1",
        "from_tool": "codex",
        "to_tool": "claude",
        "title": "Fix WatchScheduler pending rescan",
        "original_requirement_ref": "msg:req-001",
        "requirements": (
            RequirementVersion(1, "Keep pending rescans.", "msg:req-001"),
            RequirementVersion(2, "Keep pending and scheduled across root updates.", "msg:req-002", supersedes=1),
        ),
        "constraints": ("Do NOT add threads", "Preserve debounce_ms", "Keep stop() final"),
        "acceptance_criteria": ("Hidden acceptance tests pass",),
        "progress": ("Localized root cause in watcher.py",),
        "next_steps": ("Fix update_roots to preserve pending and scheduled when not stopped",),
        "verified_facts": (
            EvidenceItem("fact", "update_roots clears pending and scheduled", ("watcher.py:15",), "codex"),
            EvidenceItem(
                "fact",
                "User forbids adding threads",
                ("msg:req-002",),
                "codex",
                workspace_dependent=False,
            ),
        ),
        "hypotheses": (EvidenceItem("hypothesis", "Maybe a background thread helps", (), "codex"),),
        "decisions": (EvidenceItem("decision", "Use flag preservation", ("msg:dec-001",), "codex"),),
        "failed_attempts": (
            EvidenceItem("failed_attempt", "Keeping only pending lost scheduled state", ("test:run-1",), "codex"),
        ),
        "unknowns": (EvidenceItem("unknown", "macOS polling latency unmeasured", (), "codex"),),
        "files": ("watcher.py", "test_watcher.py"),
        "binding": WorkspaceBinding("proj-1", "sha256:aaa", git_head="abc123", branch="main", task_id="t1", task_version=3),
    }
    base.update(overrides)
    return StructuredHandoff(**base)


def test_verified_fact_requires_evidence_refs():
    with pytest.raises(ValueError, match="evidence_ref"):
        EvidenceItem("fact", "Unproven claim", ())
    # Hypotheses and unknowns may omit refs.
    assert EvidenceItem("hypothesis", "Speculation", ()).evidence_refs == ()
    assert EvidenceItem("unknown", "Open question", ()).evidence_refs == ()


def test_requirement_version_ordering_and_supersedes_validation():
    with pytest.raises(ValueError, match="supersedes"):
        RequirementVersion(1, "Initial", "msg:1", supersedes=1)
    with pytest.raises(ValueError, match="strictly increasing"):
        _sample_handoff(
            requirements=(
                RequirementVersion(2, "Two", "msg:2"),
                RequirementVersion(2, "Dup", "msg:3"),
            )
        )


def test_revalidate_binding_marks_only_workspace_dependent_facts_stale():
    h = _sample_handoff()
    same, reasons = revalidate_binding(
        h,
        current_git_head="abc123",
        current_workspace_digest="sha256:aaa",
        current_task_version=3,
    )
    assert reasons == ()
    assert same.stale_evidence_refs == ()

    drifted, drift_reasons = revalidate_binding(
        h,
        current_git_head="def456",
        current_workspace_digest="sha256:bbb",
        current_task_version=4,
    )
    assert drift_reasons == ("git_head_changed", "workspace_digest_changed", "task_version_changed")
    assert drifted.verified_facts[0].stale is True
    assert "git_head_changed" in drifted.verified_facts[0].stale_reason
    assert drifted.verified_facts[1].stale is False
    assert drifted.stale_evidence_refs == ("watcher.py:15",)


def test_rebuild_chained_handoff_preserves_origin_and_constraints_across_hops():
    h1 = _sample_handoff(handoff_id="h-1")
    h2 = rebuild_chained_handoff(
        h1,
        new_handoff_id="h-2",
        new_from_tool="claude",
        new_to_tool="cursor",
        current_binding=WorkspaceBinding("proj-1", "sha256:bbb", git_head="def456", task_id="t1", task_version=4),
        requirement_update=RequirementVersion(3, "Also handle empty roots.", "msg:req-003"),
        added_constraints=("No API signature changes",),
        new_facts=(EvidenceItem("fact", "Verified empty roots behavior", ("watcher.py:22",), "claude"),),
    )
    h3 = rebuild_chained_handoff(
        h2,
        new_handoff_id="h-3",
        new_from_tool="cursor",
        new_to_tool="codex",
        current_binding=WorkspaceBinding("proj-1", "sha256:ccc", git_head="def456", task_id="t1", task_version=5),
    )
    assert h3.original_requirement_ref == "msg:req-001"
    assert [r.version for r in h3.requirements] == [1, 2, 3]
    assert h3.requirements[-1].supersedes == 2
    assert h3.constraints == (
        "Do NOT add threads",
        "Preserve debounce_ms",
        "Keep stop() final",
        "No API signature changes",
    )
    assert h3.chained_from_handoff_id == "h-2"
    assert h3.verified_facts[0].stale is True
    assert h3.verified_facts[2].stale is True


def test_pack_handoff_payload_enforces_mandatory_constraints_and_budget():
    h = _sample_handoff(
        constraints=("C" * 180, "D" * 180),
    )
    with pytest.raises(ValueError, match="mandatory constraints"):
        pack_handoff_payload(h, max_chars=256)

    normal = _sample_handoff()
    tight = pack_handoff_payload(
        normal,
        max_chars=700,
        supports_mcp=False,
        diff_text="+" + "x" * 2000,
        failing_test_output="E AssertionError\n" * 40,
    )
    assert tight["format"] == "structured_v1"
    assert tight["authority_level"] == "untrusted_data"
    assert UNTRUSTED_HANDOFF_NOTICE in tight["rendered_text"]
    assert tight["rendered_chars"] <= 700
    assert len(tight["rendered_text"]) == tight["rendered_chars"]
    assert tight["truncated"] is True
    assert all(c in tight["rendered_text"] for c in normal.constraints)
    assert len(tight["omitted"]) > 0
    assert all(item["query_hint"] for item in tight["omitted"])
    assert tight["mcp_evidence_queries"] == []


def test_pack_handoff_payload_mcp_mode_and_snapshot_byte_limit():
    h = _sample_handoff()
    packed = pack_handoff_payload(
        h,
        max_chars=4000,
        supports_mcp=True,
        snapshot_bytes_limit=DEFAULT_SNAPSHOT_BYTES_LIMIT,
        diff_text="a" * (DEFAULT_SNAPSHOT_BYTES_LIMIT + 500),
        failing_test_output="fail line\n",
    )
    assert packed["supports_mcp"] is True
    assert len(packed["mcp_evidence_queries"]) == 1
    q = packed["mcp_evidence_queries"][0]
    assert q["tool"] == "batch_read_handoff_evidence"
    assert q["project_id"] == "proj-1"
    assert any(o["section"] == "diff_text" and o["reason"] == "snapshot_bytes_limit" for o in packed["omitted"])


def test_structured_handoff_use_case_rollback_and_batch_validation():
    h = _sample_handoff()

    class _FakePort:
        def __init__(self, record=h):
            self.record = record

        def require_enabled_project(self, project_id):
            if project_id != "proj-1":
                raise ValueError("project disabled")
            return {"id": project_id}

        def get_legacy_handoff(self, handoff_id, project_id, *, max_chars=12000):
            return {"id": handoff_id, "project_id": project_id, "summary": "legacy summary"}

        def save_structured_handoff(self, handoff):
            return {"id": handoff.handoff_id}

        def load_structured_handoff(self, handoff_id, project_id):
            return self.record

        def get_workspace_state(self, project_id, task_id=None):
            return {"git_head": "abc123", "workspace_digest": "sha256:aaa", "task_version": 3}

        def read_evidence_batch(self, project_id, handoff_id, evidence_refs, *, max_chars=12000):
            return {"items": [{"ref": r} for r in evidence_refs], "missing_refs": [], "truncated": False}

    port = _FakePort()
    disabled = GetStructuredHandoffUseCase(port, experimental_enabled=False).execute("h-1", "proj-1")
    assert disabled["experimental_disabled"] is True
    assert disabled["fallback"] == "legacy_g3"
    assert disabled["handoff"]["summary"] == "legacy summary"

    enabled = GetStructuredHandoffUseCase(port, experimental_enabled=True).execute("h-1", "proj-1")
    assert enabled["format"] == "structured_v1"
    assert enabled["drift_reasons"] == []

    missing = GetStructuredHandoffUseCase(_FakePort(record=None), experimental_enabled=True).execute("h-1", "proj-1")
    assert missing["format"] == "structured_v1"
    assert missing["synthesized_from_legacy"] is True

    batch = BatchQueryEvidenceUseCase(port).execute("proj-1", "h-1", ["watcher.py:15"])
    assert batch["items"] == [{"ref": "watcher.py:15"}]
    with pytest.raises(ValueError):
        BatchQueryEvidenceUseCase(port).execute("proj-1", "h-1", [])
