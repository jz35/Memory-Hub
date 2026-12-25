"""Unified agent identity and five-dimensional capability intersection model."""

from dataclasses import dataclass, field

CAPABILITIES: tuple[str, ...] = ("capture", "recall", "handoff", "execute", "review")


@dataclass(frozen=True)
class AgentDescriptor:
    """Static declaration of what an agent adapter supports."""

    agent_id: str
    display_name: str
    experimental: bool = False
    supported_capabilities: frozenset[str] = frozenset()
    description: str = ""

    def __post_init__(self) -> None:
        if not self.agent_id or not self.agent_id.strip():
            raise ValueError("agent_id must be non-empty")
        unknown = set(self.supported_capabilities) - set(CAPABILITIES)
        if unknown:
            raise ValueError(f"unsupported capability names: {sorted(unknown)}")


@dataclass(frozen=True)
class DeviceInstallation:
    """Observed availability of an agent on the current device."""

    agent_id: str
    instance_id: str = "default"
    available_capabilities: frozenset[str] = frozenset()
    version: str = ""
    unavailable_reasons: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AuthorizationGrant:
    """Explicit user authorization granted to an agent for a scope."""

    agent_id: str
    authorized_capabilities: frozenset[str] = frozenset()
    project_ids: frozenset[str] = frozenset()
    revoked: bool = False


@dataclass(frozen=True)
class CapabilityState:
    """Resolved intersection of supported, available, and authorized for one capability."""

    capability: str
    supported: bool
    available: bool
    authorized: bool
    effective: bool
    reason: str = ""


def resolve_effective_capabilities(
    descriptor: AgentDescriptor,
    installation: DeviceInstallation | None = None,
    grant: AuthorizationGrant | None = None,
) -> dict[str, CapabilityState]:
    """Compute effective capabilities as supported ∩ available ∩ authorized (closed by default)."""
    if installation is not None and installation.agent_id != descriptor.agent_id:
        raise ValueError("installation agent_id mismatch")
    if grant is not None and grant.agent_id != descriptor.agent_id:
        raise ValueError("authorization grant agent_id mismatch")

    states: dict[str, CapabilityState] = {}
    for cap in CAPABILITIES:
        supported = cap in descriptor.supported_capabilities
        available = bool(installation and cap in installation.available_capabilities)
        revoked = bool(grant and grant.revoked)
        authorized = bool(grant and not revoked and cap in grant.authorized_capabilities)
        effective = supported and available and authorized
        if effective:
            reason = ""
        elif not supported:
            reason = "unsupported"
        elif revoked:
            reason = "revoked"
        elif not available:
            reason = (
                installation.unavailable_reasons.get(cap, "unavailable")
                if installation is not None
                else "unavailable"
            )
        else:
            reason = "unauthorized"
        states[cap] = CapabilityState(
            capability=cap,
            supported=supported,
            available=available,
            authorized=authorized,
            effective=effective,
            reason=reason,
        )
    return states
