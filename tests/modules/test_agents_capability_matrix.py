"""Unit tests for the project-level five-capability status evaluator."""

from memory_hub.modules.agents.public import (
    ProjectCapabilityContext,
    build_default_agent_registry,
    evaluate_project_capabilities,
)


def _by_id(rows):
    return {r["agent_id"]: r for r in rows}


def test_capability_matrix_reflects_sources_policies_and_experimental():
    reg = build_default_agent_registry(include_experimental=True)
    ctx = ProjectCapabilityContext(
        project_id="p1",
        project_enabled=True,
        capture_sources={
            "codex": {"configured": True, "enabled": True, "has_messages": True},
            "claude": {"configured": True, "enabled": False, "has_messages": False},
        },
        allow_handoff_writes=False,
        collaboration_enabled=True,
        allowed_runners=frozenset({"claude"}),
        reviewer="codex",
    )
    rows = _by_id(evaluate_project_capabilities(reg, ctx))

    codex = rows["codex"]["capabilities"]
    assert codex["capture"]["effective"] is True and codex["capture"]["reason"] == ""
    assert codex["recall"]["effective"] is True
    assert codex["handoff"]["effective"] is False and codex["handoff"]["reason"] == "handoff_writes_disabled"
    assert codex["execute"]["effective"] is False and codex["execute"]["reason"] == "runner_not_authorized"
    assert codex["review"]["effective"] is True

    claude = rows["claude"]["capabilities"]
    assert claude["capture"]["effective"] is False and claude["capture"]["reason"] == "source_paused"
    assert claude["execute"]["effective"] is True
    assert claude["review"]["effective"] is False and claude["review"]["reason"] == "reviewer_not_configured"

    cursor = rows["cursor"]["capabilities"]
    assert cursor["capture"]["effective"] is False and cursor["capture"]["reason"] == "source_not_configured"
    assert cursor["execute"]["effective"] is False and cursor["execute"]["reason"] == "unsupported"
    assert cursor["review"]["effective"] is False and cursor["review"]["reason"] == "unsupported"

    ag = rows["antigravity"]
    assert ag["experimental"] is False
    assert ag["capabilities"]["capture"]["effective"] is False
    assert ag["capabilities"]["capture"]["reason"] == "source_not_configured"
    assert ag["capabilities"]["recall"]["effective"] is True
    assert ag["capabilities"]["handoff"]["effective"] is False
    assert ag["capabilities"]["handoff"]["reason"] == "handoff_writes_disabled"


def test_capability_matrix_experimental_adapter_blocked_by_default():
    from memory_hub.modules.agents.public import AgentDescriptor, AgentRegistry

    class _ExpAdapter:
        descriptor = AgentDescriptor("exp-agent", "Exp Agent", experimental=True, supported_capabilities=frozenset({"capture"}))

    reg = AgentRegistry()
    reg.register_capture(_ExpAdapter())
    ctx = ProjectCapabilityContext(project_id="p1", project_enabled=True, capture_sources={"exp-agent": {"configured": True, "enabled": True}})
    exp = _by_id(evaluate_project_capabilities(reg, ctx, include_experimental=True))["exp-agent"]
    assert exp["experimental"] is True
    assert exp["capabilities"]["capture"]["effective"] is False
    assert exp["capabilities"]["capture"]["reason"] == "experimental"
    assert evaluate_project_capabilities(reg, ctx, include_experimental=False) == []


def test_capability_matrix_paused_project_and_disabled_collaboration():
    reg = build_default_agent_registry(include_experimental=False)
    ctx = ProjectCapabilityContext(
        project_id="p1",
        project_enabled=False,
        capture_sources={"codex": {"configured": True, "enabled": True, "has_messages": True}},
        allow_handoff_writes=True,
        collaboration_enabled=False,
    )
    rows = _by_id(evaluate_project_capabilities(reg, ctx, include_experimental=False))
    assert "antigravity" in rows
    for cap in ("capture", "recall", "handoff", "execute", "review"):
        assert rows["codex"]["capabilities"][cap]["effective"] is False
        assert rows["codex"]["capabilities"][cap]["reason"] == "project_paused"
