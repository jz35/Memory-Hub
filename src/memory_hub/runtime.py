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
    agent_registry: object | None = None

    def _pause_claims(self, paused):
        self.agent_worker.paused = paused
        self.collaboration_worker.paused = paused
        self.collaboration_loop.reviewer.paused = paused

    def pause_agents(self):
        # Serialize the snapshot with all three claim paths.
        with self.store.lock:
            active = self.store.db.execute("""
                SELECT EXISTS(SELECT 1 FROM agent_runs WHERE status IN ('queued','running'))
                    OR EXISTS(SELECT 1 FROM collaboration_tasks
                              WHERE execution_state IN ('claimed','running') AND owner_epoch=?)
                    OR EXISTS(SELECT 1 FROM collaboration_review_jobs WHERE phase='running')
            """, (self.collaboration_worker.epoch,)).fetchone()[0]
            self._pause_claims(True)
            return bool(active)

    def resume_agents(self):
        with self.store.lock:
            self._pause_claims(False)

    def request_stop(self):
        self.discovery.stopping = True
        self.collector.stop.set()
        self.collaboration_loop.request_stop()
        self.collaboration_worker.request_stop()
        if self.sync.worker:
            self.sync.worker.request_stop()
        self.agent_worker.request_stop()


@dataclass
class RuntimeSlot:
    value: Runtime | None = None


def require_runtime(slot: RuntimeSlot) -> Runtime:
    if slot.value is None:
        raise ServiceUnavailable()
    return slot.value
