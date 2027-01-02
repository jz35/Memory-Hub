"""Unified AgentAdapter bundle and central registry resolving all five capabilities."""

from dataclasses import dataclass

from ..domain.capabilities import (
    AgentDescriptor,
    AuthorizationGrant,
    CapabilityState,
    DeviceInstallation,
    resolve_effective_capabilities,
)
from .ports import (
    CaptureAdapter,
    ExecuteAdapter,
    HandoffAdapter,
    RecallAdapter,
    ReviewAdapter,
)


@dataclass(frozen=True)
class UnifiedAgentAdapter:
    """Single registry entry bundling every capability adapter implemented by an agent."""

    descriptor: AgentDescriptor
    capture: CaptureAdapter | None = None
    recall: RecallAdapter | None = None
    handoff: HandoffAdapter | None = None
    execute: ExecuteAdapter | None = None
    review: ReviewAdapter | None = None

    def available_adapters(self) -> frozenset[str]:
        """Return capability names with a concrete adapter instance attached."""
        present = set()
        for cap in ("capture", "recall", "handoff", "execute", "review"):
            if getattr(self, cap) is not None:
                present.add(cap)
        return frozenset(present)


class AgentRegistry:
    """Central registry for built-in, declarative, and custom agent adapters."""

    def __init__(self, *, custom_capture_factory=None, execute_adapter_factory=None) -> None:
        self._descriptors: dict[str, AgentDescriptor] = {}
        self._capture: dict[str, CaptureAdapter] = {}
        self._recall: dict[str, RecallAdapter] = {}
        self._handoff: dict[str, HandoffAdapter] = {}
        self._execute: dict[str, ExecuteAdapter] = {}
        self._review: dict[str, ReviewAdapter] = {}
        self._custom_capture_factory = custom_capture_factory
        self._execute_adapter_factory = execute_adapter_factory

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

    def register_recall(self, agent_id: str, adapter: RecallAdapter, *, replace: bool = False) -> None:
        if agent_id not in self._descriptors:
            raise KeyError(f"unknown agent_id: {agent_id}")
        if not replace and agent_id in self._recall:
            raise ValueError(f"recall adapter already registered: {agent_id}")
        self._recall[agent_id] = adapter

    def register_handoff(self, agent_id: str, adapter: HandoffAdapter, *, replace: bool = False) -> None:
        if agent_id not in self._descriptors:
            raise KeyError(f"unknown agent_id: {agent_id}")
        if not replace and agent_id in self._handoff:
            raise ValueError(f"handoff adapter already registered: {agent_id}")
        self._handoff[agent_id] = adapter

    def register_execute(self, agent_id: str, adapter: ExecuteAdapter, *, replace: bool = False) -> None:
        if agent_id not in self._descriptors:
            raise KeyError(f"unknown agent_id: {agent_id}")
        if not replace and agent_id in self._execute:
            raise ValueError(f"execute adapter already registered: {agent_id}")
        self._execute[agent_id] = adapter

    def register_review(self, agent_id: str, adapter: ReviewAdapter, *, replace: bool = False) -> None:
        if agent_id not in self._descriptors:
            raise KeyError(f"unknown agent_id: {agent_id}")
        if not replace and agent_id in self._review:
            raise ValueError(f"review adapter already registered: {agent_id}")
        self._review[agent_id] = adapter

    def register_agent(self, bundle: UnifiedAgentAdapter, *, replace: bool = False) -> None:
        """Register an agent descriptor together with any attached capability adapters."""
        agent_id = bundle.descriptor.agent_id
        self.register_descriptor(bundle.descriptor, replace=replace)
        if bundle.capture is not None:
            self.register_capture(bundle.capture, replace=replace)
        if bundle.recall is not None:
            self.register_recall(agent_id, bundle.recall, replace=replace)
        if bundle.handoff is not None:
            self.register_handoff(agent_id, bundle.handoff, replace=replace)
        if bundle.execute is not None:
            self.register_execute(agent_id, bundle.execute, replace=replace)
        if bundle.review is not None:
            self.register_review(agent_id, bundle.review, replace=replace)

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

    def has_execute(self, agent_id: str) -> bool:
        return agent_id in self._execute

    def get_execute(self, agent_id: str) -> ExecuteAdapter:
        if agent_id not in self._execute:
            raise KeyError(f"no execute adapter registered for agent_id: {agent_id}")
        return self._execute[agent_id]

    def get_recall(self, agent_id: str) -> RecallAdapter:
        if agent_id not in self._recall:
            raise KeyError(f"no recall adapter registered for agent_id: {agent_id}")
        return self._recall[agent_id]

    def get_handoff(self, agent_id: str) -> HandoffAdapter:
        if agent_id not in self._handoff:
            raise KeyError(f"no handoff adapter registered for agent_id: {agent_id}")
        return self._handoff[agent_id]

    def get_review(self, agent_id: str) -> ReviewAdapter:
        if agent_id not in self._review:
            raise KeyError(f"no review adapter registered for agent_id: {agent_id}")
        return self._review[agent_id]

    def list_execute_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._execute))

    def list_capture_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._capture))

    def list_handoff_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._handoff))

    def register_runner(self, runner, *, replace: bool = True) -> None:
        """Register a WorkerRunner as an ExecuteAdapter without breaking descriptor state."""
        if self._execute_adapter_factory is None:
            raise RuntimeError("execute_adapter_factory is not configured")
        caps = runner.capabilities()
        agent_id = caps.runner_id
        if agent_id not in self._descriptors:
            self.register_descriptor(
                AgentDescriptor(
                    agent_id=agent_id,
                    display_name=agent_id,
                    supported_capabilities=frozenset({"execute"}),
                )
            )
        elif "execute" not in self._descriptors[agent_id].supported_capabilities:
            prev = self._descriptors[agent_id]
            self.register_descriptor(
                AgentDescriptor(
                    agent_id=prev.agent_id,
                    display_name=prev.display_name,
                    experimental=prev.experimental,
                    supported_capabilities=prev.supported_capabilities | {"execute"},
                    description=prev.description,
                ),
                replace=True,
            )
        self.register_execute(agent_id, self._execute_adapter_factory(agent_id, runner), replace=replace)

    def get_adapter(self, agent_id: str) -> UnifiedAgentAdapter:
        """Return the unified adapter bundle aggregating every registered capability."""
        desc = self.get_descriptor(agent_id)
        return UnifiedAgentAdapter(
            descriptor=desc,
            capture=self._capture.get(agent_id),
            recall=self._recall.get(agent_id),
            handoff=self._handoff.get(agent_id),
            execute=self._execute.get(agent_id),
            review=self._review.get(agent_id),
        )

    def list_adapters(self, *, include_experimental: bool = True) -> list[UnifiedAgentAdapter]:
        return [self.get_adapter(d.agent_id) for d in self.list_descriptors(include_experimental=include_experimental)]

    def resolve_capture_for_source(
        self, source_tool: str, custom_spec: dict | None = None
    ) -> CaptureAdapter | None:
        """Resolve the CaptureAdapter for a configured source, including custom JSONL specs."""
        if custom_spec:
            if self._custom_capture_factory is None:
                return None
            return self._custom_capture_factory(source_tool, custom_spec)
        return self._capture.get(source_tool)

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
