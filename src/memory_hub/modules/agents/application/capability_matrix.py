"""Project-level five-capability status evaluation built on the unified intersection rule."""

from dataclasses import dataclass, field

from ..domain.capabilities import (
    CAPABILITIES,
    AuthorizationGrant,
    DeviceInstallation,
)
from .registry import AgentRegistry


@dataclass(frozen=True)
class ProjectCapabilityContext:
    """Observed device and project state used to compute effective per-agent capabilities."""

    project_id: str
    project_enabled: bool
    capture_sources: dict[str, dict] = field(default_factory=dict)
    allow_handoff_writes: bool = True
    collaboration_enabled: bool = False
    allowed_runners: frozenset[str] = frozenset()
    reviewer: str = ""
    device_available_agents: dict[str, frozenset[str]] = field(default_factory=dict)
    unavailable_reasons: dict[str, dict[str, str]] = field(default_factory=dict)


def _agent_capability_state(
    agent_id: str,
    experimental: bool,
    supported: frozenset[str],
    ctx: ProjectCapabilityContext,
) -> tuple[DeviceInstallation, AuthorizationGrant]:
    available: set[str] = set()
    reasons: dict[str, str] = dict(ctx.unavailable_reasons.get(agent_id, {}))

    if agent_id in ctx.device_available_agents:
        available.update(ctx.device_available_agents[agent_id])
    else:
        available.update(supported)

    if experimental:
        for cap in supported:
            available.discard(cap)
            reasons.setdefault(cap, "experimental")

    source_info = ctx.capture_sources.get(agent_id, {})
    src_configured = bool(source_info.get("configured", False))
    src_enabled = bool(source_info.get("enabled", False))

    if "capture" in supported and not src_configured:
        available.discard("capture")
        reasons.setdefault("capture", "source_not_configured")

    if "review" in supported and not ctx.reviewer:
        available.discard("review")
        reasons.setdefault("review", "reviewer_not_configured")

    authorized: set[str] = set()
    if ctx.project_enabled and not experimental:
        if src_configured and src_enabled:
            authorized.add("capture")
        elif "capture" in supported and src_configured and not src_enabled:
            reasons.setdefault("capture", "source_paused")
        authorized.add("recall")
        if ctx.allow_handoff_writes:
            authorized.add("handoff")
        if ctx.collaboration_enabled and agent_id in ctx.allowed_runners:
            authorized.add("execute")
        if ctx.collaboration_enabled and ctx.reviewer == agent_id:
            authorized.add("review")

    installation = DeviceInstallation(
        agent_id=agent_id,
        available_capabilities=frozenset(available),
        unavailable_reasons=reasons,
    )
    grant = AuthorizationGrant(
        agent_id=agent_id,
        authorized_capabilities=frozenset(authorized),
        project_ids=frozenset({ctx.project_id}) if ctx.project_enabled else frozenset(),
        revoked=False,
    )
    return installation, grant


def evaluate_project_capabilities(
    registry: AgentRegistry,
    ctx: ProjectCapabilityContext,
    *,
    include_experimental: bool = True,
) -> list[dict]:
    """Return structured 5-capability status rows for every registered agent in one project."""
    rows: list[dict] = []
    for desc in registry.list_descriptors(include_experimental=include_experimental):
        installation, grant = _agent_capability_state(
            desc.agent_id, desc.experimental, desc.supported_capabilities, ctx
        )
        states = registry.resolve_capabilities(desc.agent_id, installation, grant)
        cap_views: dict[str, dict] = {}
        for cap in CAPABILITIES:
            st = states[cap]
            reason = st.reason
            if not st.effective and st.supported:
                if not ctx.project_enabled:
                    reason = "project_paused"
                elif desc.experimental:
                    reason = "experimental"
                elif cap == "capture" and reason == "unauthorized":
                    source_info = ctx.capture_sources.get(desc.agent_id, {})
                    reason = "source_paused" if source_info.get("configured") else "source_not_configured"
                elif cap == "handoff" and not ctx.allow_handoff_writes and reason == "unauthorized":
                    reason = "handoff_writes_disabled"
                elif cap == "execute" and reason == "unauthorized":
                    reason = (
                        "runner_not_authorized" if ctx.collaboration_enabled else "collaboration_disabled"
                    )
                elif cap == "review" and reason in ("unauthorized", "unavailable"):
                    if not ctx.collaboration_enabled:
                        reason = "collaboration_disabled"
                    elif ctx.reviewer != desc.agent_id:
                        reason = "reviewer_not_configured"
            cap_views[cap] = {
                "supported": st.supported,
                "available": st.available,
                "authorized": st.authorized,
                "effective": st.effective,
                "reason": reason,
            }
        rows.append(
            {
                "agent_id": desc.agent_id,
                "display_name": desc.display_name,
                "experimental": desc.experimental,
                "capabilities": cap_views,
            }
        )
    return rows
