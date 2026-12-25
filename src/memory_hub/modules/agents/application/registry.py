"""In-memory AgentRegistry resolving descriptors, capture adapters, and capability intersections."""

from ..domain.capabilities import (
    AgentDescriptor,
    AuthorizationGrant,
    CapabilityState,
    DeviceInstallation,
    resolve_effective_capabilities,
)
from .ports import CaptureAdapter


class AgentRegistry:
    """Central registry for built-in, declarative, and experimental agent adapters."""

    def __init__(self) -> None:
        self._descriptors: dict[str, AgentDescriptor] = {}
        self._capture: dict[str, CaptureAdapter] = {}

    def register_descriptor(self, descriptor: AgentDescriptor, *, replace: bool = False) -> None:
        if not replace and descriptor.agent_id in self._descriptors:
            raise ValueError(f"agent descriptor already registered: {descriptor.agent_id}")
        self._descriptors[descriptor.agent_id] = descriptor

    def register_capture(self, adapter: CaptureAdapter, *, replace: bool = False) -> None:
        agent_id = adapter.descriptor.agent_id
        if "capture" not in adapter.descriptor.supported_capabilities:
            raise ValueError(f"adapter {agent_id!r} must declare 'capture' capability")
        if not replace and agent_id in self._capture:
            raise ValueError(f"capture adapter already registered: {agent_id}")
        self._descriptors[agent_id] = adapter.descriptor
        self._capture[agent_id] = adapter

    def get_descriptor(self, agent_id: str) -> AgentDescriptor:
        if agent_id not in self._descriptors:
            raise KeyError(f"unknown agent_id: {agent_id}")
        return self._descriptors[agent_id]

    def get_capture(self, agent_id: str) -> CaptureAdapter:
        if agent_id not in self._capture:
            raise KeyError(f"no capture adapter registered for agent_id: {agent_id}")
        return self._capture[agent_id]

    def has_capture(self, agent_id: str) -> bool:
        return agent_id in self._capture

    def list_descriptors(self, *, include_experimental: bool = True) -> list[AgentDescriptor]:
        items = list(self._descriptors.values())
        if not include_experimental:
            items = [d for d in items if not d.experimental]
        return sorted(items, key=lambda d: d.agent_id)

    def resolve_capabilities(
        self,
        agent_id: str,
        installation: DeviceInstallation | None = None,
        grant: AuthorizationGrant | None = None,
    ) -> dict[str, CapabilityState]:
        return resolve_effective_capabilities(self.get_descriptor(agent_id), installation, grant)
