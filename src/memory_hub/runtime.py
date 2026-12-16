"""The objects a running hub shares across MCP, administration and the browser."""

from dataclasses import dataclass, field


class ServiceUnavailable(Exception):
    """The process is accepting connections before the database lifespan is ready."""


@dataclass
class SyncRuntime:
    client: object | None = None
    worker: object | None = None
    state: str = "disabled"


@dataclass
class Runtime:
    config: object
    store: object
    collector: object | None = None
    discovery: object | None = None
    scout: object | None = None
    integration: object | None = None
    sync: SyncRuntime = field(default_factory=SyncRuntime)
    sync_controls: object | None = None
    last_mcp_call: dict | None = None
    agent_worker: object | None = None
    collaboration_worker: object | None = None
    collaboration_loop: object | None = None


@dataclass
class RuntimeSlot:
    value: Runtime | None = None


def require_runtime(slot: RuntimeSlot) -> Runtime:
    if slot.value is None:
        raise ServiceUnavailable()
    return slot.value
